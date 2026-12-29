"""Original session and workspace approvals are separate from receipt of file bytes."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from selection_fixture import selected_proofs
from skill_import_fixture import decide_example
from sqlalchemy import text
from test_browser_operations_db import LISTING, SHIPMENTS, SPEC, browser_connection
from test_capabilities_db import approval, service
from test_link_dispatch_db import APP, WEB, Link, operation
from test_platform_skills_db import confirm
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from tool_invocation_support import read_skill, request_call

from app.application.workbench import program_inbox as inbox
from app.application.workbench.runner import Runner
from app.application.workbench.skill_use import FIELD
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
    ConnectionCreate,
    PairedTarget,
    SelectionPut,
    digest,
    tool_key,
)
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_inbox import OriginalDecision
from app.domain.workbench.tool_operations import McpOperation
from app.infrastructure.workbench.platform_skills import platform_catalog
from app.infrastructure.workbench.repository import WorkbenchRepository

RAW = (Path(__file__).parent / "examples/fulfillment/shipments.csv").read_bytes()


class Source:
    def __init__(self):
        self.files = {}
        self.sent = 0
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.gate.set()
        self.content: bytes | None = RAW
        self.local_sent = 0

    def documents(self, form, key):
        assert form.format.path == "/export" and key in self.files
        self.order = key
        return self

    async def original(self, file, authorize):
        listing, raw = self.files[self.order]
        assert file.model_dump() == listing
        await authorize()
        self.sent += 1
        self.started.set()
        await self.gate.wait()
        if self.content is None:
            raise CapabilityOutcomeUnknown("lost")
        return self.content if listing == LISTING else raw


def stock_export(packs):
    """Two separately reviewed desktop forms for the same inventory question."""
    field = "snapshot" if packs else "batch"
    target = dict(
        mode="desktop",
        image="Depot.exe" if packs else "Warehouse.exe",
        binary=("2" if packs else "3") * 64,
        version="2.0" if packs else "1.2",
    )
    policy = operation("stock_export", target, listing=True)
    assert policy.local
    binding = policy.local.model_dump()
    binding.update(
        argument_field=field,
        result_field="export" if packs else "file",
        description="Read a net inventory export",
    )
    binding["form"].update(
        heading="Depot stock" if packs else "Inventory",
        textbox="Snapshot" if packs else "Batch",
        button="Find packages" if packs else "Find pieces",
        echo="Snapshot ID" if packs else "Batch ID",
        label="Export" if packs else "Balance file",
    )
    reviewed = type(policy.local).model_validate(binding)
    return McpOperation.model_validate(
        dict(
            policy.model_dump(),
            local=reviewed,
            version="2" if packs else "1",
            operation="read_stock",
            capability_ref="inventory",
            descriptor_digest=digest(reviewed.descriptor(policy.tool_name)),
            resources=[dict(resource_role="batch", argument_path=[field])],
        )
    )


def file_operations(desktop=None):
    if not desktop:
        return (SHIPMENTS,)
    if desktop in ("shipments", "browser"):
        policy = WEB if desktop == "browser" else APP
        assert policy.local
        return SHIPMENTS, operation("local_manifest", policy.local.target, listing=True)
    assert desktop in ("each-v1", "packs-v2")
    return SHIPMENTS, stock_export(desktop == "packs-v2")


def manifest(name, raw):
    return dict(
        name=name, sha256=sha256(raw).hexdigest(), version="r13", bytes=len(raw)
    )


async def attach_desktop(svc, source, sid, name, raw, profile):
    class Transfer(Link):
        lookup_key = "DEMO-12"
        relay_user = "relay-" + str(OWNER)
        account = "Reader " + profile

        async def collect_original(self, request, authorize):
            assert (
                request.file.model_dump() == self.listing
                and request.request == self.request
            )
            await authorize()
            source.local_sent += 1
            source.sent += 1
            return raw

    svc.link_service = Transfer("manifest", listing=manifest(name, raw))
    async with svc.repo.transaction():
        env = (await svc.repo.get_session(sid, owner_actor_id=OWNER))["environment_id"]
        device = (await svc.repo.get_environment(env, owner_actor_id=OWNER))[
            "device_id"
        ]
        await svc.repo.put_relay_identity(
            OWNER,
            relay_user=Transfer.relay_user,
            agent_token_ciphertext="a",
            sandbox_token_ciphertext="b",
        )
    return await svc.library.create_connection(
        OWNER,
        ConnectionCreate(
            operation_id=uuid4(),
            name="Desktop " + profile,
            service_id=SPEC.service_id,
            service_revision=1,
            auth="none",
            account_label=Transfer.account,
            target=PairedTarget(
                location="local_browser" if profile == "browser" else "local_desktop",
                environment_id=env,
                device_id=device,
            ),
        ),
    )


@asynccontextmanager
async def listings(db, monkeypatch, files, *, desktop=None, skill=None):
    operations = file_operations(desktop)
    async with browser_connection(
        db, monkeypatch, SHIPMENTS, additional=operations[1:]
    ) as (
        repo,
        svc,
        worker,
        installed,
        sid,
    ):
        key = tool_key(installed["id"], "lookup")
        source = Source()
        chosen = [key]
        local_key = None
        local_name = None
        local_args = {}
        if desktop:
            local_name = (
                "shipments.csv"
                if desktop in ("shipments", "browser")
                else "inventory.csv"
            )
            local = await attach_desktop(
                svc, source, sid, local_name, dict(files)[local_name], desktop
            )
            assert len(operations) == 2
            policy = operations[1]
            assert policy.local
            local_args = {policy.local.argument_field: "DEMO-12"}
            local_key = tool_key(local["id"], policy.tool_name)
            chosen.append(local_key)
        if skill:
            svc.platform_skills = platform_catalog()
            package = await confirm(svc, svc.platform_skills[skill].offer)
        selected = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(selected, *chosen),
                skill_revisions={UUID(package["id"]): package["revision"]}
                if skill
                else {},
                purpose="Check file listing",
            ),
        )
        runtime = await svc.turns.prepare(OWNER, sid)
        token = runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        claims: list[tuple[tuple[str, str, str], OriginalDecision]] = []
        for index, (name, raw) in enumerate(files):
            order = f"DEMO-{12 + index}"
            listing = manifest(name, raw)
            source.files[order] = (listing, raw)
            worker.value = listing
            svc.browser_executor = worker
            local_order = local_key if name == local_name else None
            arguments = local_args if local_order else dict(order=order)
            if skill:
                await read_skill(
                    svc, sid, token, {"skill_id": package["id"], "path": "SKILL.md"}
                )
                arguments = {**arguments, FIELD: package["id"]}
            requested = await request_call(
                svc, sid, token, local_order or key, arguments
            )
            call = await repo.capability_call(OWNER, requested["call_id"])
            args = (OWNER, sid, call["id"])
            with pytest.raises(NotFound):
                await inbox.inspect(svc, *args)
            assert (await svc.actions.decide(OWNER, call["id"], approval(call)))[
                "status"
            ] == "succeeded"
            svc.browser_executor = source
            offer = await inbox.inspect(svc, *args)
            assert (
                offer.status == "available"
                and offer.target.file.model_dump() == listing
            )
            assert not await repo.original_receipt(OWNER, call["id"])
            claims.append(
                (args, OriginalDecision(action="download", basis=offer.basis))
            )
        assert source.sent == 0
        yield svc, source, claims


@pytest.mark.parametrize("desktop", [None, "browser", "shipments"])
async def test_skill_listing_rechecks_original_read_after_turn(
    db, monkeypatch, desktop
):
    skill = "desktop-interaction" if desktop == "shipments" else "web-interaction"
    async with listings(
        db, monkeypatch, [("shipments.csv", RAW)], desktop=desktop, skill=skill
    ) as (svc, source, claims):
        [(args, decision)] = claims
        owner, sid, action = args
        call = await svc.repo.capability_call(owner, action)
        evidence = call["detail"]["skill_basis"]
        current = await svc.repo.capability_runtime_by_session(sid)
        runtime = current["runtime"]
        async with svc.repo.transaction():
            await svc.repo.capability_runtime_event(
                sid, runtime["scope_id"], runtime["turn_id"], started=False
            )
        await svc.turns.prepare(owner, sid)
        assert (await inbox.inspect(svc, *args)).basis == decision.basis
        assert source.sent == 0
        receipt = await inbox.decide(svc, *args, decision)
        assert receipt.status == "staged"
        assert await inbox.decide(svc, *args, decision) == receipt
        assert source.sent == 1
        await decide_example(svc, owner, evidence["skill_id"], "disable")
        assert (await inbox.inspect(svc, *args)).status == "revoked"
        assert (await inbox.decide(svc, *args, decision)).status == "revoked"
        assert source.sent == 1


async def test_skill_listing_rejects_lost_read_before_transfer(db, monkeypatch):
    async with listings(
        db, monkeypatch, [("shipments.csv", RAW)], skill="web-interaction"
    ) as (svc, source, claims):
        [(args, decision)] = claims
        call = await svc.repo.capability_call(OWNER, args[2])
        async with db.begin() as session:
            await session.execute(
                text(
                    "UPDATE workbench_session_events SET payload=payload-'text_end' WHERE id=:id"
                ),
                {"id": call["detail"]["skill_basis"]["read_id"]},
            )
        with pytest.raises(CapabilityError):
            await inbox.decide(svc, *args, decision)
        assert not source.sent and not await svc.repo.original_receipt(OWNER, args[2])


@asynccontextmanager
async def listed(db, monkeypatch):
    async with listings(db, monkeypatch, [("shipments.csv", RAW)]) as (
        svc,
        source,
        claims,
    ):
        [(args, decision)] = claims
        yield svc, source, args, decision


async def test_verified_owner_claim_and_discard(db, monkeypatch):
    async with listed(db, monkeypatch) as (svc, source, args, body):
        for actor, sid in [(str(uuid4()), args[1]), (OWNER, uuid4())]:
            with pytest.raises(NotFound):
                await inbox.decide(svc, actor, sid, args[2], body)
        changed = body.model_copy(update=dict(basis="0" * 64))
        with pytest.raises(StaleStateVersion):
            await inbox.decide(svc, *args, changed)
        assert not source.sent
        result = await inbox.decide(svc, *args, body)
        assert result.status == "staged" and result.received_at
        assert (
            result
            == await inbox.decide(svc, *args, body)
            == await inbox.inspect(svc, *args)
        )
        assert source.sent == 1
        with pytest.raises(IdempotencyConflict):
            await inbox.decide(svc, *args, changed)
        async with db() as s:
            data = (
                await s.execute(text("select sealed from workbench_program_inbox"))
            ).scalar_one()
            assert RAW not in data and svc.cipher.decrypt(data).endswith(RAW)
        assert "data_base64" not in result.model_dump_json()
        cleared = await inbox.decide(
            svc, *args, body.model_copy(update=dict(action="discard"))
        )
        assert cleared.status == "discarded" and cleared.cleared_at
        assert cleared == await inbox.decide(svc, *args, body)
        assert source.sent == 1
        async with db() as s:
            assert (
                await s.execute(text("select sealed from workbench_program_inbox"))
            ).scalar_one() is None


@pytest.mark.parametrize("change", ["version", "binary", "stopped"])
@pytest.mark.parametrize("staged", [False, True])
async def test_changed_source_cannot_reuse_a_previous_export(
    db, monkeypatch, change, staged
):
    name = "inventory.csv"
    raw = (Path(__file__).parent / "examples/fulfillment" / name).read_bytes()
    async with listings(db, monkeypatch, [(name, raw)], desktop="each-v1") as (
        svc,
        source,
        claims,
    ):
        [(args, decision)] = claims
        original = await inbox.inspect(svc, *args)
        if staged:
            receipt = await inbox.decide(svc, *args, decision)
            assert receipt.status == "staged"
        policy = stock_export(False)
        if change == "stopped":
            async with db.begin() as session:
                stopped = await session.scalar(
                    text(
                        "UPDATE workbench_mcp_deployments SET status='stopped' "
                        "WHERE service_id=:service AND status='ready' RETURNING revision"
                    ),
                    dict(service=SPEC.service_id),
                )
                assert stopped == 1
        else:
            # Keep the tool, file and form identical. Only the installed app changed.
            document = policy.model_dump()
            document["local"]["target"][change] = (
                "1.3" if change == "version" else "4" * 64
            )
            revised = McpOperation.model_validate(document)
            assert policy.descriptor_digest == revised.descriptor_digest
            assert policy.policy_digest != revised.policy_digest
            policy = revised
        async with db() as session:
            current = service(
                WorkbenchRepository(session), operations=(SHIPMENTS, policy)
            )
            current.link_service = svc.link_service
            assert not (await inbox.available(current, OWNER, None)).items
            if staged:
                view = await inbox.inspect(current, *args)
                assert view.status == "revoked" and not view.cleared_at
                cleared = await inbox.decide(current, *args, decision)
                assert cleared.status == "revoked" and cleared.cleared_at
                assert cleared.target == original.target
                assert await inbox.inspect(current, *args) == cleared
            else:
                with pytest.raises(CapabilityError):
                    await inbox.decide(current, *args, decision)
                assert not await current.repo.original_receipt(OWNER, args[-1])
            assert source.sent == source.local_sent == int(staged)
            assert (
                await session.scalar(
                    text("SELECT count(sealed) FROM workbench_program_inbox")
                )
                == 0
            )
            assert (
                await session.scalar(text("SELECT count(*) FROM workbench_calls")) == 1
            )


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "selection",
        "credential",
        "workspace",
        "timeout",
        "content",
        "lost",
        "approval",
    ],
)
async def test_cleanup_and_ambiguous_download_cannot_reopen_the_claim(
    db, monkeypatch, case
):
    async with listed(db, monkeypatch) as (svc, source, args, body):
        if case == "content":
            source.content = b"X" + RAW[1:]
        if case == "lost":
            source.content = None
        if case == "timeout":
            source.gate.clear()
            request = asyncio.create_task(inbox.decide(svc, *args, body))
            await asyncio.wait_for(source.started.wait(), 3)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        else:
            await inbox.decide(svc, *args, body)
        async with db.begin() as s:
            await s.execute(
                text(
                    "update workbench_program_inbox set checked_at=now()-interval '10 seconds'"
                )
            )
            if case == "timeout":
                await s.execute(
                    text(
                        "update workbench_program_inbox set approved_at=now()-interval '2 minutes'"
                    )
                )
            if case == "expired":
                await s.execute(
                    text(
                        "update workbench_program_inbox set expires_at=clock_timestamp()-interval '1 second'"
                    )
                )
            if case == "selection":
                await s.execute(
                    text(
                        "update workbench_capability_selections set revision=revision+1"
                    )
                )
            if case == "credential":
                await s.execute(
                    text("update workbench_capability_assets set revision=revision+1")
                )
            if case == "approval":
                await s.execute(
                    text(
                        """UPDATE workbench_interactions SET response=response-'answer_id' WHERE id=(SELECT interaction_id FROM workbench_calls WHERE id=:id)"""
                    ),
                    dict(id=args[-1]),
                )
            if case == "workspace":
                await s.execute(
                    text(
                        "update workbench_sandboxes set provision_revision=gen_random_uuid()"
                    )
                )
        expected = {
            "expired": "expired",
            "timeout": "unknown",
            "lost": "unknown",
            "content": "failed",
        }.get(case, "revoked")
        assert (await inbox.inspect(svc, *args)).status == expected

        @asynccontextmanager
        async def stores():
            async with db() as session:
                yield WorkbenchRepository(session)

        def factory(repo):
            worker = service(repo, operations=(SHIPMENTS,))
            worker.browser_executor = source
            return worker

        runner = Runner(
            stores,
            connector=MagicMock(),
            publisher=MagicMock(),
            runner_id="inbox-sweep",
            capabilities=factory,
        )
        await runner._call_receipts()
        assert (await svc.repo.original_receipt(OWNER, args[-1])).status == expected
        result = await inbox.decide(svc, *args, body)
        assert result.status == expected and source.sent == 1
        assert (result.cleared_at is not None) == (expected in ("revoked", "expired"))
        async with db() as s:
            assert (
                await s.execute(text("select sealed from workbench_program_inbox"))
            ).scalar_one() is None


async def test_other_window_can_only_check_or_clear_a_running_download(db, monkeypatch):
    async with listed(db, monkeypatch) as (svc, source, args, body):
        source.gate.clear()
        task = asyncio.create_task(inbox.decide(svc, *args, body))
        try:
            await asyncio.wait_for(source.started.wait(), 3)
            async with db() as s:
                other = service(WorkbenchRepository(s), operations=(SHIPMENTS,))
                other.browser_executor = source
                assert (await inbox.decide(other, *args, body)).status == "requesting"
                discarded = await inbox.decide(
                    other, *args, body.model_copy(update=dict(action="discard"))
                )
                assert discarded.status == "discarded"
        finally:
            source.gate.set()
        assert await task == discarded
        assert source.sent == 1 and await inbox.inspect(svc, *args) == discarded
