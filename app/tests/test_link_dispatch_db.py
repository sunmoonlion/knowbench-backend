"""Paired reads use the real call ledger. Only Windows I/O is simulated."""

import json
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from mcp_services_fixture import directory
from selection_fixture import selected_proofs
from sqlalchemy import text
from test_browser_operations_db import LISTING, ORDER, SPEC
from test_capabilities_db import Remote, approval, service
from test_link_inventory_db import report
from test_link_operations import receipt_factory
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.application.workbench.capabilities import Capabilities
from app.application.workbench.link_control import control
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
    ConnectionCreate,
    LinkControl,
    PairedTarget,
    SelectionPut,
    digest,
    tool_key,
)
from app.domain.workbench.capability_contract import Call
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.link_inventory import DRIVER, FILES
from app.domain.workbench.link_operations import Begin, LinkBinding
from app.domain.workbench.mcp_services import lookup_digest, verify_operations
from app.domain.workbench.skill_execution import public_call
from app.domain.workbench.tool_operations import McpOperation
from app.infrastructure.workbench.repository import WorkbenchRepository

MANIFEST = dict(
    kind="file_manifest",
    version_label="Revision",
    bytes_label="Bytes",
    sha256_label="SHA-256",
)


def operation(name, target, *, listing=False):
    binding = LinkBinding.model_validate(
        dict(
            description="Read one record",
            argument_field="order",
            result_field="received",
            form=dict(
                heading="Delivery",
                textbox="Number",
                button="Check",
                echo="Reference",
                label="File" if listing else "Arrived",
                format=MANIFEST if listing else "date",
            ),
            target=target,
            driver_digest=FILES["cua-driver.exe"],
            driver_version=DRIVER,
        )
    )
    return McpOperation.model_validate(
        dict(
            ORDER.model_dump(exclude={"browser"}),
            local=binding,
            tool_name=name,
            descriptor_digest=digest(binding.descriptor(name)),
        )
    )


WEB = operation(
    "local_page", dict(mode="browser", site="https://store.example.test/check")
)
APP = operation(
    "local_app",
    dict(mode="desktop", image="Delivery.exe", binary="1" * 64, version="1.2.3"),
)
OPS = (ORDER, WEB, APP)
SITE = SPEC.model_copy(
    update=dict(
        locations=tuple(p.location for p in OPS), lookup_digest=lookup_digest(OPS)
    )
)


class Link:
    svc: Capabilities
    lookup_key = "ABC"
    relay_user = "relay-owner"
    account = "User Seven"

    def __init__(self, mode, *, listing=LISTING):
        self.mode = mode
        self.listing = listing
        self.starts = 0
        self.reads = 0
        self.probes = 0

    async def call(self, relay_user, method, params, *, wait_seconds):
        assert relay_user == self.relay_user
        if method == "ui/inventory":
            self.probes += 1
            return report(params)
        assert method == "ui/receipt"
        self.reads += 1
        assert params == self.request.model_dump(exclude={"task"})
        return self.result.model_dump()

    async def run_local(self, request, review):
        self.starts += 1
        self.request = request
        assert (
            request.task.key == self.lookup_key and request.task.account == self.account
        )
        make = receipt_factory(request)
        if self.mode == "controls":
            await self.controls(request, review, make)
        if self.mode == "stop":
            for _ in range(2):
                await control(
                    self.svc,
                    OWNER,
                    request.action_id,
                    LinkControl(command="stop", generation=1, control_revision=0),
                )
            assert (await review(make(revision=1))).directive == "stop"
            stopped = make(revision=2).model_copy(
                update={"status": "stopped", "reason": "cancelled"}
            )
            await review(stopped)
            return stopped
        if request.task.target.mode == "browser":
            ask = make(status="waiting", pending="launch", revision=5)
            assert (await review(ask)).challenge == ask.challenge
            first = ("launch_sent", "launched")
        else:
            first = ()
        fill = make(*first, "approved", revision=9, status="waiting", pending="fill")
        assert (await review(fill)).challenge == fill.challenge
        query = make(
            "fill_sent", "filled", revision=12, status="waiting", pending="query"
        )
        assert (await review(query)).challenge == query.challenge
        self.result = make(
            "query_sent",
            "verified",
            revision=15,
            status="completed",
            value=self.listing if self.mode.startswith("manifest") else "2026-04-18",
        )
        if self.mode == "adapter_fault":
            raise RuntimeError("local private error")
        if self.mode in ("loss", "manifest_loss"):
            raise TimeoutError
        await review(self.result)
        return self.result

    async def controls(self, request, review, make):
        repo = self.svc.repo
        async with repo.transaction():
            await repo.session.execute(
                text(
                    "UPDATE workbench_calls SET updated_at=now()-interval '3 minutes' WHERE id=:id"
                ),
                dict(id=request.action_id),
            )
            await repo.recover_calls(OWNER, request.task.session_id)

        async def apply(command, revision):
            return await control(
                self.svc,
                OWNER,
                request.action_id,
                LinkControl(command=command, generation=1, control_revision=revision),
            )

        for _ in range(2):
            assert (await apply("pause", 0))["local_progress"]["control_revision"] == 1
        with pytest.raises(CapabilityError):
            await apply("resume", 1)
        assert (await review(make(revision=1))).directive == "pause"
        assert (await review(make(status="paused", revision=2))).directive == "poll"
        with pytest.raises(CapabilityError):
            await apply("stop", 0)
        await apply("resume", 1)
        assert (await review(make(status="paused", revision=2))).directive == "resume"


@asynccontextmanager
async def paired_call(db, monkeypatch, mode):
    listing = mode.startswith("manifest")
    policy = WEB if mode in ("ok", "manifest_web", "view_web") else APP
    if listing:
        assert policy.local
        policy = operation(policy.tool_name, policy.local.target, listing=True)
    operations = tuple(policy if op.tool_name == policy.tool_name else op for op in OPS)
    choices = [policy.tool_name]
    if mode.startswith("view_"):
        assert policy.local
        other = policy.local.model_copy(
            update={
                "form": policy.local.form.model_copy(
                    update={"button": "Forecast", "label": "Estimated"}
                ),
                "result_field": "estimate",
            }
        )
        operations += (
            policy.model_copy(
                update={
                    "local": other,
                    "tool_name": "forecast",
                    "operation": "check_estimate",
                    "descriptor_digest": digest(other.descriptor("forecast")),
                }
            ),
        )
        choices.append("forecast")
    site = SITE.model_copy(update={"lookup_digest": lookup_digest(operations)})
    verify_operations([site], operations)
    directory(monkeypatch, site)
    device = uuid4()
    env, _, sid = await seed(db, operations=operations, device_id=str(device))
    async with db.begin() as s:
        await s.execute(
            text(
                "UPDATE workbench_mcp_deployments SET config_digest=:hash WHERE service_id=:id"
            ),
            dict(hash=site.fingerprint, id=site.service_id),
        )
        await WorkbenchRepository(s).put_relay_identity(
            OWNER,
            relay_user="relay-owner",
            agent_token_ciphertext="a",
            sandbox_token_ciphertext="b",
        )
    async with db() as s:
        repo = WorkbenchRepository(s)
        link = Link(mode)
        remote = Remote()
        svc = link.svc = service(repo, remote, operations=operations)
        svc.link_service = link
        assert policy.local
        paired = PairedTarget(
            location=policy.local.location,
            environment_id=UUID(str(env)),
            device_id=device,
        )
        connection = ConnectionCreate(
            operation_id=uuid4(),
            name="Shipping",
            service_id=SITE.service_id,
            service_revision=1,
            auth="none",
            account_label="User Seven",
            target=paired,
        )
        if mode == "ok":
            old = connection.model_dump(exclude={"target"})
            with pytest.raises(ValueError, match="execution"):
                ConnectionCreate.model_validate(dict(old, execution="cloud_browser"))
            with pytest.raises(CapabilityError, match="explicit reviewed"):
                await svc.library.create_connection(
                    OWNER, ConnectionCreate.model_validate(old)
                )
            assert link.starts == link.probes == 0
            async with repo.transaction():
                assert not await s.scalar(
                    text("SELECT 1 FROM workbench_mcp_setups WHERE operation_id=:op"),
                    {"op": connection.operation_id},
                )
        installed = await svc.library.create_connection(OWNER, connection)
        assert {t["name"] for t in installed["detail"]["tools"]} == set(choices)
        if listing or mode in ("ok", "controls"):
            from app.application.workbench.formal_methods import FormalMethods
            from app.domain.workbench.formal_execution import same_implementation
            from app.domain.workbench.formal_method_admission_generated import (
                FormalMethodSource,
            )

            async with repo.transaction():
                await repo.session.execute(
                    text(
                        "INSERT INTO auth_user(id,issuer,subject,roles,scopes) VALUES (:o,'test','author','[]','[]')"
                    ),
                    {"o": OWNER},
                )
            methods = FormalMethods(repo, operations=operations)
            [entry] = (await methods.sources("author"))["items"]
            assert entry["asset_id"] is None and entry["asset_revision"] is None
            assert (
                entry["local"]["location"] == policy.location
                and entry["local"]
                == policy.formal_fields()["local"].model_dump(mode="json")
                and entry["local"]["policy_digest"] != policy.policy_digest
            )
            assert all(
                k not in json.dumps(entry)
                for k in [
                    str(device),
                    str(env),
                    str(installed["id"]),
                    "User Seven",
                    "relay-owner",
                    "cua-driver",
                ]
            )
            [installed_ref] = methods._sources(installed, "author", now=methods.now())
            assert same_implementation(
                FormalMethodSource.model_validate(entry), installed_ref
            )
            from types import SimpleNamespace

            from app.application.workbench.business_actions import _rules

            leaf = SimpleNamespace(
                definition=SimpleNamespace(
                    procedure=SimpleNamespace(implementation=installed_ref)
                )
            )
            assert _rules(None, None, leaf, policy.operation) is None
            changed = dict(entry, local=dict(entry["local"], policy_digest="d" * 64))
            assert not same_implementation(
                FormalMethodSource.model_validate(changed), installed_ref
            )
            altered = dict(installed, detail=dict(installed["detail"], paired=None))
            assert not methods._sources(altered, "author", now=methods.now())
        selected = await svc.choices.selection(OWNER, sid)
        assert selected["operation_accounts"][0]["paired"] == paired.model_dump(
            mode="json"
        )
        key = tool_key(installed["id"], policy.tool_name)
        assert (
            next(
                t
                for a in selected["operation_accounts"]
                for t in a["tools"]
                if t["key"] == key
            )["local"]["location"]
            == policy.location
        )
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(
                    selected, *(tool_key(installed["id"], name) for name in choices)
                ),
                purpose="Check delivery",
            ),
        )
        runtime = await svc.turns.prepare(OWNER, sid)
        token = runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        requested = await request_call(svc, sid, token, key, {"order": "ABC"})
        cid = requested["call_id"]
        call = await repo.capability_call(OWNER, cid)
        terms = public_call(call)["detail"]["approval"]
        assert (
            terms["paired"] == paired.model_dump(mode="json")
            and not terms["read_until"]
        )
        assert not link.starts
        if listing:
            assert terms["local"]["format"] == MANIFEST == entry["local"]["format"]
        if mode == "stale":
            async with repo.transaction():
                await s.execute(
                    text(
                        "UPDATE workbench_environments SET device_id=:new WHERE id=:id"
                    ),
                    dict(id=env, new=str(uuid4())),
                )
        yield svc, link, remote, call


@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "loss",
        "adapter_fault",
        "controls",
        "stop",
        "stale",
        "manifest_web",
        "manifest_loss",
    ],
)
async def test_device_approval_controls_and_recovery(db, monkeypatch, mode):
    listing = mode.startswith("manifest")
    async with paired_call(db, monkeypatch, mode) as (svc, link, remote, call):
        cid = call["id"]
        result = await svc.actions.decide(OWNER, cid, approval(call))
        from app.application.workbench.resource_history import detail

        history = await detail(svc.repo, OWNER, cid)
        assert history.provider_fee == "no_increment" and history.amount is None
        assert history.billing_pending and not history.billing_receipts
        if mode in ("stop", "stale"):
            assert result["status"] == "failed" and not remote.calls
            assert link.starts == int(mode == "stop")
            if mode == "stop":
                assert result["local_progress"]["status"] == "stopped"
                assert len(result["local_progress"]["events"]) == 1
            return
        inspect = LinkControl(command="inspect", generation=1, control_revision=0)
        if mode in ("loss", "manifest_loss", "adapter_fault"):
            assert result["status"] == "unknown", result
            assert "local private error" not in str(result)
            with pytest.raises(WorkbenchError):
                await control(svc, str(uuid4()), cid, inspect)
            assert link.reads == 0 and history.status == "unknown"
            result = await control(svc, OWNER, cid, inspect)
            recovered = await detail(svc.repo, OWNER, cid)
            assert recovered.status == "succeeded"
            assert recovered.provider_fee == history.provider_fee
        assert result["status"] == "succeeded", result["detail"]["result"]
        assert result["detail"]["result"]["structuredContent"] == dict(
            order="ABC", received=LISTING if listing else "2026-04-18"
        )
        view = Call.model_validate(result)
        assert view.local_progress and view.local_progress.status == "completed"
        assert view.local_progress.events[-1].stage == "verified"
        assert "challenge" not in json.dumps(
            result, default=str
        ) and "relay-owner" not in json.dumps(result, default=str)
        await svc.actions.decide(OWNER, cid, approval(call))
        await control(svc, OWNER, cid, inspect)
        assert (
            link.reads == int(mode in ("loss", "manifest_loss", "adapter_fault"))
            and link.starts == 1
            and link.probes == 2
        )
        assert not remote.calls


@pytest.mark.parametrize("mode", ["view_app", "view_web"])
async def test_local_result_guides_a_separate_permitted_action(db, monkeypatch, mode):
    from test_capabilities_db import required_runtime
    from tool_invocation_support import observe_capability_call

    from app.application.workbench.gateway_helpers import action_result

    async with paired_call(db, monkeypatch, mode) as (svc, link, remote, source):
        sid = source["session_id"]
        result = await svc.actions.decide(OWNER, source["id"], approval(source))
        assert result["status"] == "succeeded"
        prior = await required_runtime(svc.repo, sid)
        async with svc.repo.transaction():
            await svc.repo.capability_runtime_event(
                sid, prior["scope_id"], prior["turn_id"], started=False
            )
        fresh = await svc.turns.prepare(
            OWNER, sid, result_recipient=prior["result_recipient"]
        )
        token = fresh["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        args = {"call_id": source["id"]}
        meta = await observe_capability_call(svc, sid, "action_result", args)
        async with svc.gateway.verified_helper(
            sid, token, "action_result", args, meta
        ) as (
            row,
            _,
            invocation,
        ):
            value = await action_result(svc, row, token, invocation, source["id"])
        view = value["result"]["view"]
        assert view["choices"] == [
            dict(tool="forecast", input="Number", submit="Forecast", result="Estimated")
        ]
        assert "relay-owner" not in str(view) and link.account not in str(view)
        assert "Delivery.exe" not in str(view) and "https:" not in str(view)
        key = tool_key(source["connection_id"], "forecast")
        proposed = await request_call(svc, sid, token, key, {"order": "ABC"})
        call = await svc.repo.capability_call(OWNER, proposed["call_id"])
        assert link.starts == 1 and call["status"] == "awaiting_approval"
        assert public_call(call)["detail"]["view_origin"]["call_id"] == source["id"]
        done = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert done["status"] == "succeeded" and link.starts == 2
        assert link.reads == 0 and not remote.calls


def change_driver(monkeypatch, policy, *, version=False):
    from app.domain.workbench import link_inventory

    spec = policy.model_dump()
    if policy.local:
        if version:
            monkeypatch.setattr(link_inventory, "DRIVER", "reviewed-test-build")
            spec["local"]["driver_version"] = link_inventory.DRIVER
        else:
            monkeypatch.setitem(link_inventory.FILES, "cua-driver.exe", "7" * 64)
            spec["local"]["driver_digest"] = link_inventory.FILES["cua-driver.exe"]
    else:
        spec["browser"]["inventory"]["version"] = "replacement"
    return McpOperation.model_validate(spec)


@pytest.mark.parametrize(
    ("policy", "version"),
    [(ORDER, True), (APP, False), (APP, True), (WEB, False), (WEB, True)],
)
def test_driver_change_preserves_only_the_portable_lookup(monkeypatch, policy, version):
    replacement = change_driver(monkeypatch, policy, version=version)
    assert policy.descriptor_digest == replacement.descriptor_digest
    assert policy.formal_fields() == replacement.formal_fields()
    assert policy.resolve({"order": "ABC"}) != replacement.resolve({"order": "ABC"})
    ops = (replacement,)
    previous = SPEC.model_copy(
        update=dict(locations=(policy.location,), lookup_digest=lookup_digest([policy]))
    )
    with pytest.raises(ValueError, match="without service review"):
        verify_operations([previous], ops)
    reviewed = previous.model_copy(update=dict(lookup_digest=lookup_digest(ops)))
    verify_operations([reviewed], ops)


@pytest.mark.parametrize("policy", [WEB, APP])
def test_portable_lookup_still_pins_scope_and_target(policy):
    for change in ("permission", "control", "target"):
        spec = policy.model_dump()
        if change == "permission":
            spec["resources"][0]["allowed_values"] = ("ABC",)
        elif change == "control":
            spec["local"]["form"]["button"] = "Other"
        elif policy.location == "local_browser":
            spec["local"]["target"]["site"] = "https://store.example.test/other"
        else:
            spec["local"]["target"]["binary"] = "a" * 64
        updated = McpOperation.model_validate(spec)
        assert updated.descriptor_digest == policy.descriptor_digest
        assert updated.formal_fields() != policy.formal_fields()


@pytest.mark.parametrize("change", ["driver", "stopped"])
async def test_superseded_lookup_offers_only_decline(db, monkeypatch, change):
    async with paired_call(db, monkeypatch, "controls") as (svc, link, remote, call):
        cid, sid = call["id"], call["session_id"]
        [before] = await svc.actions.calls(OWNER, sid)
        assert "accept" in before["business_decision"]["options"]
        policy = APP
        if change == "driver":
            policy = change_driver(monkeypatch, APP)
        else:
            async with db.begin() as s:
                await s.execute(
                    text(
                        "UPDATE workbench_mcp_deployments SET status='stopped' WHERE service_id=:id"
                    ),
                    dict(id=SITE.service_id),
                )
        current = service(svc.repo, remote, operations=(policy,))
        current.link_service = link
        [after] = await current.actions.calls(OWNER, sid, cid)
        assert after["business_decision"]["options"] == ["decline"]
        assert (
            after["digest"] == before["digest"]
            and after["status"] == "awaiting_approval"
        )
        with pytest.raises(CapabilityError):
            await current.actions.decide(OWNER, cid, approval(call))
        denied = await current.actions.decide(OWNER, cid, approval(call, "decline"))
        assert denied["status"] == "declined"
        assert link.starts == link.reads == 0 and link.probes == 1 and not remote.calls


@pytest.mark.parametrize("damage", ["request", "account", "receipt"])
async def test_invalid_saved_link_evidence_stays_unknown(db, monkeypatch, damage):
    async with paired_call(db, monkeypatch, "loss") as (svc, link, remote, call):
        cid = call["id"]
        result = await svc.actions.decide(OWNER, cid, approval(call))
        assert result["status"] == "unknown"
        request = link.request.model_dump()
        request["task"]["account"] = "Changed"
        if damage == "account":
            request["task_digest"] = digest(request["task"])
        receipt = None
        if damage == "receipt":
            request = link.request.model_dump()
            receipt = link.result.model_dump()
            del receipt["value"]
        async with db.begin() as s:
            await s.execute(
                text("""
                    UPDATE workbench_link_actions SET request=CAST(:request AS jsonb),
                        receipt=CAST(:receipt AS jsonb) WHERE call_id=:id
                """),
                dict(
                    id=cid,
                    request=json.dumps(request),
                    receipt=json.dumps(receipt) if receipt else None,
                ),
            )
        with pytest.raises(CapabilityOutcomeUnknown):
            await control(
                svc,
                OWNER,
                cid,
                LinkControl(command="inspect", generation=1, control_revision=0),
            )
        assert (await svc.repo.capability_call(OWNER, cid))["status"] == "unknown"
        assert not link.reads and link.starts == 1 and not remote.calls


@pytest.mark.parametrize("version", [False, True])
async def test_unknown_link_after_driver_change_only_reads_original(
    db, monkeypatch, version
):
    async with paired_call(db, monkeypatch, "loss") as (svc, link, remote, call):
        cid = call["id"]
        result = await svc.actions.decide(OWNER, cid, approval(call))
        assert result["status"] == "unknown"
        replacement = change_driver(monkeypatch, APP, version=version)
        current = service(svc.repo, remote, operations=(replacement,))
        current.link_service = link
        read = LinkControl(command="inspect", generation=1, control_revision=0)
        with pytest.raises(ValueError):
            Begin.model_validate(link.request.model_dump())
        history = await control(current, OWNER, cid, read)
        assert history["status"] == "succeeded"
        assert (
            history["detail"]["result"]["structuredContent"]["received"] == "2026-04-18"
        )
        assert history == await control(current, OWNER, cid, read)
        assert link.reads == link.starts == 1 and link.probes == 2 and not remote.calls
