"""End-to-end authorization boundaries with a synthetic sandbox transport."""

import base64
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from mcp_services_fixture import MAIL, directory
from mcp_services_fixture import service as registered_service
from selection_fixture import selected_proofs
from sqlalchemy import text
from test_capabilities_db import Remote, approval, service
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.application.workbench.browser_channel import PROTOCOL, BrowserChannel
from app.domain.workbench.browser_operations import BrowserBinding, text_proof
from app.domain.workbench.capabilities import (
    CapabilityError,
    CloudTarget,
    ConnectionCreate,
    SelectionPut,
    digest,
    tool_key,
)
from app.domain.workbench.capability_contract import Call
from app.domain.workbench.errors import NotFound
from app.domain.workbench.mcp_services import lookup_digest, verify_registry
from app.domain.workbench.operation_defaults import options
from app.domain.workbench.skill_execution import public_call
from app.domain.workbench.tool_operations import McpOperation
from app.infrastructure.workbench.repository import WorkbenchRepository

WEB = BrowserBinding.model_validate(
    dict(
        description="Look up a delivery date",
        form=dict(
            entry=MAIL,
            result_path="/detail",
            parameter="item",
            textbox="Order",
            button="Lookup",
            heading="Order ",
            label="Date",
            format="date",
        ),
        inventory=dict(
            driver="@playwright/mcp",
            version="fixture",
            protocol="2025-06-18",
            engine="1",
            browser="2",
            tools={
                name: "3" * 64
                for name in [
                    "browser_click",
                    "browser_type",
                    "browser_snapshot",
                    "browser_navigate",
                ]
            },
        ),
        argument_field="order",
        result_field="received",
    )
)
ORDER = McpOperation.model_validate(
    dict(
        service_url=MAIL,
        tool_name="lookup",
        capability_ref="delivery",
        operation="read_receipt",
        version="1",
        effect="read",
        browser=WEB,
        descriptor_digest=digest(WEB.descriptor("lookup")),
        resources=[dict(resource_role="order", argument_path=["order"])],
        formal_execution_cost=dict(
            currency="CNY",
            incremental_cost="0",
            evidence_reference="fixture",
            evidence_digest="sha256:" + "4" * 64,
        ),
    )
)


SPEC = registered_service(MAIL).model_copy(
    update={
        "authentication": ("none",),
        "locations": ("cloud_browser",),
        "lookup_digest": lookup_digest([ORDER]),
    }
)


LISTING = dict(
    name="shipments.csv",
    version="r13",
    bytes=544,
    sha256="c69056675267b8c936480a3123426540ce092daf463bb5a00f032a80c0359f60",
)
MANIFEST = BrowserBinding.model_validate(
    dict(
        WEB.model_dump(),
        description="Check a shipment file listing",
        result_field="file",
        form=dict(
            WEB.form.model_dump(),
            label="发货明细",
            format=dict(
                kind="file_manifest",
                path="/export",
                version_label="文件版本",
                bytes_label="字节数",
                sha256_label="SHA-256",
            ),
        ),
    )
)
SHIPMENTS = McpOperation.model_validate(
    dict(
        ORDER.model_dump(),
        version="2",
        browser=MANIFEST,
        descriptor_digest=digest(MANIFEST.descriptor("lookup")),
    )
)


class Worker:
    def __init__(self):
        self.docs = []
        self.loss = False
        self.changed = False
        self.opens = 0
        self.corrupt = False
        self.value: object = "2026-12-04"

    @asynccontextmanager
    async def connect(self, owner, run):
        self.opens += 1
        self.seq = 0
        self.inspect = False
        yield self

    async def send(self, frame):
        if "key" in frame:
            self.crypt = AESGCM(base64.b64decode(frame["key"]))
        if "inspect" in frame:
            assert frame == dict(inspect=self.challenge)
            self.inspect = True
        if "plan" in frame:
            self.ident = dict(action=frame["action"], generation=frame["generation"])
            self.key = frame["plan"]["argument"]

    def documents(self, form, key):
        return self

    async def read(self, n, authorize):
        await authorize()
        self.docs.append(n)
        if self.loss and n == 3:
            raise EOFError()
        return str(n)

    async def receive(self):
        self.seq += 1
        if self.seq == 1:
            self.challenge = str(uuid4())
            payload: dict = dict(
                kind="inventory",
                challenge=self.challenge,
                inventory=WEB.inventory.model_dump(),
            )
            if self.changed:
                payload["inventory"]["version"] = "different"
        elif self.inspect:
            payload = dict(kind="inspected", challenge=self.challenge)
        elif self.corrupt and self.seq == 8:
            payload = dict(kind="verified")
        else:

            def msg(step, n):
                return dict(
                    self.ident,
                    kind="step",
                    seq=n,
                    step=step,
                    proof=text_proof(self.challenge if n == 1 else str(n)),
                )

            payload = [
                msg("navigate", 1),
                dict(self.ident, kind="document", seq=1),
                msg("type", 2),
                msg("submit", 3),
                dict(self.ident, kind="document", seq=3),
                msg("verify", 4),
                dict(
                    self.ident,
                    kind="verified",
                    seq=4,
                    proof=text_proof("4"),
                    entryDigest=text_proof("1"),
                    resultDigest=text_proof("3"),
                    argument=self.key,
                    value=self.value,
                ),
            ][self.seq - 2]
        return base64.b64encode(
            self.crypt.encrypt(
                self.seq.to_bytes(12, "big"),
                json.dumps(payload).encode(),
                PROTOCOL.encode(),
            )
        ).decode()


async def test_sealed_response_only_valid_once():
    worker = Worker()
    worker.seq = 0
    channel = BrowserChannel(worker)
    await channel.open()
    frame = await worker.receive()
    from unittest.mock import AsyncMock

    worker.receive = AsyncMock(return_value=frame)
    assert json.loads(await channel.receive())["kind"] == "inventory"
    with pytest.raises(OSError):
        await channel.receive()
    with pytest.raises(OSError):
        await channel.open()


def test_no_network_fallback_mixed_site_or_extra_input():
    verify_registry([SPEC], "test", [], [ORDER])
    with pytest.raises(ValueError, match="without service review"):
        verify_registry(
            [SPEC],
            "test",
            [],
            [
                ORDER.model_copy(
                    update={
                        "browser": WEB.model_copy(
                            update={
                                "form": WEB.form.model_copy(update={"button": "Other"})
                            }
                        )
                    }
                )
            ],
        )
    with pytest.raises(ValueError):
        verify_registry([registered_service(MAIL)], "test", [], [ORDER])
    with pytest.raises(ValueError):
        verify_registry([SPEC], "test", [], [])
    for payload in [
        dict(order="abc", url=MAIL),
        dict(order="../a"),
        dict(order="a&b"),
        dict(order=True),
    ]:
        with pytest.raises(CapabilityError):
            ORDER.resolve(payload)


@asynccontextmanager
async def browser_connection(db, monkeypatch, policy=ORDER, *, additional=()):
    operations = (policy, *additional)
    spec = SPEC.model_copy(
        update=dict(
            lookup_digest=lookup_digest(operations),
            locations=tuple(op.location for op in operations),
        )
    )
    directory(monkeypatch, spec)
    _, _, sid = await seed(db, operations=operations)
    remote = Remote()
    worker = Worker()
    async with db.begin() as s:
        await s.execute(
            text(
                "UPDATE workbench_mcp_deployments SET config_digest=:hash WHERE service_id=:id"
            ),
            dict(hash=spec.fingerprint, id=spec.service_id),
        )
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote, operations=operations)
        svc.browser_executor = worker
        installed = await svc.create_connection(
            OWNER,
            ConnectionCreate(
                operation_id=uuid4(),
                name="Shipping",
                service_id=spec.service_id,
                service_revision=1,
                auth="none",
                target=CloudTarget(location="cloud_browser"),
            ),
        )
        yield repo, svc, worker, installed, sid


def test_listing_pins_the_exact_read_and_never_accepts_a_destination():
    from hashlib import sha256
    from pathlib import Path

    from app.domain.workbench.browser_operations import FileListing

    raw = (Path(__file__).parent / "examples/fulfillment/shipments.csv").read_bytes()
    assert len(raw) == LISTING["bytes"] and sha256(raw).hexdigest() == LISTING["sha256"]
    assert SHIPMENTS.descriptor_digest != ORDER.descriptor_digest
    assert (
        SHIPMENTS.formal_fields()["browser"].model_dump()["format"]
        == MANIFEST.preview()["format"]
    )
    with pytest.raises(ValueError):
        verify_registry([SPEC], "test", [], [SHIPMENTS])
    for extra in [
        dict(url=MAIL),
        dict(path="/tmp/name"),
        dict(sha256="f" * 63),
        dict(name="../orders"),
        dict(name="ARGUMENTS.json"),
        dict(version=""),
        dict(bytes=True),
        dict(bytes=0),
        dict(bytes=524289),
    ]:
        with pytest.raises(ValueError):
            FileListing.model_validate({**LISTING, **extra})
    for extra in [
        dict(path="/detail"),
        dict(path="//other"),
        dict(path="/../data"),
        dict(path="/mcp"),
        dict(bytes_label="文件"),
        dict(url=MAIL),
    ]:
        form = MANIFEST.form.model_dump()
        form["format"].update(extra)
        with pytest.raises(ValueError):
            BrowserBinding.model_validate(dict(MANIFEST.model_dump(), form=form))


@pytest.mark.parametrize(
    "value,status",
    [
        (LISTING, "succeeded"),
        ("2026-12-04", "failed"),
        (dict(LISTING, href=MAIL), "unknown"),
    ],
)
async def test_only_approved_listing_and_no_repeat_after_verification(
    db, monkeypatch, value, status
):
    async with browser_connection(db, monkeypatch, SHIPMENTS) as (
        repo,
        svc,
        worker,
        installed,
        sid,
    ):
        worker.value = value
        key = tool_key(installed["id"], "lookup")
        selected = await svc.selection(OWNER, sid)
        await svc.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(selected, key),
                purpose="Check file listing",
            ),
        )
        runtime = await svc.prepare(OWNER, sid)
        token = runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        requested = await request_call(svc, sid, token, key, dict(order="DEMO-12"))
        call = await repo.capability_call(OWNER, requested["call_id"])
        scope = public_call(call)["detail"]["approval"]["browser"]
        assert scope == MANIFEST.preview() and worker.docs == []
        result = await svc.decide(OWNER, call["id"], approval(call))
        assert result["status"] == status, result["detail"]["result"]
        original = await svc.decide(OWNER, call["id"], approval(call))
        assert (
            original["status"] == status and worker.docs == [1, 3] and worker.opens == 2
        )
        with pytest.raises(NotFound):
            await repo.capability_call(str(uuid4()), call["id"])
        if status == "succeeded":
            assert original["detail"]["result"]["structuredContent"] == dict(
                order="DEMO-12", file=LISTING
            )
        else:
            assert "structuredContent" not in original["detail"]["result"]


async def test_formal_catalog_pins_only_the_reviewed_read_and_never_the_account(
    db, monkeypatch
):
    from test_source_licenses import license_record

    from app.application.workbench.formal_methods import FormalMethods
    from app.domain.workbench.formal_execution import same_implementation
    from app.domain.workbench.formal_method_admission_generated import (
        FormalMethodSource,
    )

    async with browser_connection(db, monkeypatch) as (repo, _, worker, installed, _):
        async with repo.transaction():
            await repo.session.execute(
                text("""INSERT INTO auth_user(id,issuer,subject,roles,scopes)
                       VALUES (:o,'test','author','[]','[]')"""),
                {"o": OWNER},
            )
        methods = FormalMethods(repo, operations=(ORDER,))
        [pending] = (await methods.sources("author"))["items"]
        assert pending["license_basis"] == "pending"
        license = license_record(pending)
        methods = FormalMethods(repo, operations=(ORDER,), source_licenses=(license,))
        [entry] = (await methods.sources("author"))["items"]
        assert entry["license_basis"] == license.basis
        assert entry["asset_id"] is None and entry["asset_revision"] is None
        assert entry["browser"]["result_path"] == WEB.form.result_path
        assert entry["browser"]["sends"] == "order"
        assert entry["browser"]["returns"] == "received"
        assert not any(
            key in json.dumps(entry)
            for key in [str(installed["id"]), "anonymous", "@playwright"]
        )
        ref = FormalMethodSource.model_validate(entry)
        [local] = methods._sources(installed, "author", now=methods.now())
        assert same_implementation(ref, local)
        assert not same_implementation(ref, ref)
        changed = dict(entry["browser"], result_path="/different")
        assert not same_implementation(
            FormalMethodSource.model_validate(dict(entry, browser=changed)), local
        )
        with pytest.raises(CapabilityError):
            await methods.registry.execution_asset(OWNER, ref)
        with pytest.raises(CapabilityError):
            await methods._source(OWNER, "author", ref)
        for status in ("incomplete", "unknown", "stale"):
            assert not methods._sources(
                dict(installed, mcp_sync={"status": status}),
                "author",
                now=methods.now(),
            )
        assert not methods._sources(
            dict(installed, mcp_sync={"held": ["lookup"]}), "author", now=methods.now()
        )
        assert not methods._sources(
            dict(installed, status="disabled"), "author", now=methods.now()
        )
        assert worker.opens == 1 and worker.docs == []


@pytest.mark.parametrize("mode", ["ok", "loss", "changed", "invalid", "replaced"])
async def test_owner_approval_and_no_replay_after_dispatch(db, monkeypatch, mode):
    async with browser_connection(db, monkeypatch) as (
        repo,
        svc,
        worker,
        installed,
        sid,
    ):
        key = tool_key(installed["id"], "lookup")
        assert worker.opens == 1 and worker.docs == []
        assert installed["detail"]["account_label"] == "anonymous"
        assert not options(svc.operations, installed)[key]["pin"]
        selected = await svc.selection(OWNER, sid)
        assert (
            next(
                t
                for a in selected["operation_accounts"]
                for t in a["tools"]
                if t["key"] == key
            )["browser"]
            == WEB.preview()
        )
        await svc.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(selected, key),
                purpose="Check delivery",
            ),
        )
        runtime = await svc.prepare(OWNER, sid)
        token = runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        requested = await request_call(svc, sid, token, key, {"order": "ABC"})
        call = await repo.capability_call(OWNER, requested["call_id"])
        assert public_call(call)["detail"]["approval"]["browser"]["site"] == MAIL
        assert worker.docs == []
        if mode == "replaced":
            [before] = await svc.calls(OWNER, sid)
            assert "accept" in before["business_decision"]["options"]
            data = ORDER.model_dump()
            data["browser"]["inventory"]["version"] = "replacement"
            current = service(repo, operations=(McpOperation.model_validate(data),))
            current.browser_executor = worker
            [after] = await current.calls(OWNER, sid, call["id"])
            assert after["business_decision"]["options"] == ["decline"]
            with pytest.raises(CapabilityError):
                await current.decide(OWNER, call["id"], approval(call))
            assert worker.opens == 1 and not worker.docs
            return
        worker.corrupt = mode == "invalid"
        worker.loss = mode == "loss"
        worker.changed = mode == "changed"
        result = await svc.decide(OWNER, call["id"], approval(call))
        expected = {
            "ok": "succeeded",
            "loss": "unknown",
            "invalid": "unknown",
            "changed": "failed",
        }[mode]
        assert result["status"] == expected, result["detail"]["result"]
        if mode == "ok":
            assert result["detail"]["result"]["structuredContent"] == dict(
                order="ABC", received="2026-12-04"
            )
        [row] = await repo.capability_calls(OWNER, sid)
        view = Call.model_validate(public_call(row))
        assert Call.model_validate(result).browser_steps == view.browser_steps
        from app.application.workbench.resource_history import detail

        history = await detail(repo, OWNER, call["id"])
        assert history.provider_fee == "no_increment" and history.amount is None
        assert history.approval and history.approval.verified_zero_cost
        assert history.billing_pending and not history.billing_receipts
        assert "evidence_reference" not in history.model_dump_json()
        events = [e.event for e in view.browser_steps or []]
        assert events[0] == "claimed"
        assert (
            events[-1]
            == {
                "ok": "verified",
                "loss": "request",
                "invalid": "verify",
                "changed": "claimed",
            }[mode]
        )
        assert not await repo.record_browser_step(
            OWNER, call["id"], 1, 0, "claimed", None
        )
        await svc.decide(OWNER, call["id"], approval(call))
        assert isinstance(svc.remote, Remote)
        assert worker.opens == 2 and not svc.remote.calls
        assert worker.docs == ([] if mode == "changed" else [1, 3])
        if mode == "ok":
            from connection_change_fixture import confirm

            await confirm(svc, OWNER, installed["id"], "pause", installed["revision"])
            after_pause = await detail(repo, OWNER, call["id"])
            assert after_pause.approval is None and after_pause.current == "withdrawn"
            assert after_pause.provider_fee == history.provider_fee
            assert after_pause.status == history.status == "succeeded"
            assert worker.opens == 2 and worker.docs == [1, 3]


def test_reviewed_fee_requires_the_complete_original_terms():
    from app.domain.workbench.call_approval import action_digest, recorded_zero_cost
    from app.domain.workbench.tool_operations import reviewed_zero_cost

    terms = ORDER.formal_execution_cost
    assert terms
    record = terms.model_dump()
    frozen = {"operation": {"formal_execution_cost": record}}
    identity = action_digest(frozen)
    assert recorded_zero_cost({**frozen, "result": {"isError": False}}, identity)
    assert not recorded_zero_cost(frozen, "0" * 64)
    for broken in (
        {"incremental_cost": "0"},
        dict(record, evidence_digest="incomplete"),
        dict(record, currency="USD"),
        dict(record, incremental_cost="1"),
        dict(record, unreviewed=True),
        None,
    ):
        assert not reviewed_zero_cost(broken)
