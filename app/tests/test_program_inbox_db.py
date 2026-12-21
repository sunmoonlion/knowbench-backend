"""Original session and workspace approvals are separate from receipt of file bytes."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_browser_operations_db import LISTING, SHIPMENTS, SPEC, browser_connection
from test_capabilities_db import approval, service
from test_link_dispatch_db import APP, Link, operation
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.application.workbench import program_inbox as inbox
from app.application.workbench.runner import Runner
from app.domain.workbench.capabilities import (
    CapabilityOutcomeUnknown,
    ConnectionCreate,
    PairedTarget,
    SelectionPut,
    tool_key,
)
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_inbox import OriginalDecision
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


def file_operations(mixed):
    if not mixed:
        return (SHIPMENTS,)
    assert APP.local
    return SHIPMENTS, operation("local_manifest", APP.local.target, listing=True)


def manifest(name, raw):
    return dict(
        name=name, sha256=sha256(raw).hexdigest(), version="r13", bytes=len(raw)
    )


async def attach_desktop(svc, source, sid, raw):
    class Transfer(Link):
        async def collect_original(self, request, authorize):
            assert (
                request.file.model_dump() == self.listing
                and request.request == self.request
            )
            await authorize()
            source.local_sent += 1
            source.sent += 1
            return raw

    svc.link_service = Transfer("manifest", listing=manifest("shipments.csv", raw))
    async with svc.repo.transaction():
        env = (await svc.repo.get_session(sid, owner_actor_id=OWNER))["environment_id"]
        device = (await svc.repo.get_environment(env, owner_actor_id=OWNER))[
            "device_id"
        ]
        await svc.repo.put_relay_identity(
            OWNER,
            relay_user="relay-owner",
            agent_token_ciphertext="a",
            sandbox_token_ciphertext="b",
        )
    return await svc.create_connection(
        OWNER,
        ConnectionCreate(
            operation_id=uuid4(),
            name="Desktop shipments",
            service_id=SPEC.service_id,
            service_revision=1,
            auth="none",
            account_label="User Seven",
            target=PairedTarget(
                location="local_desktop", environment_id=env, device_id=device
            ),
        ),
    )


@asynccontextmanager
async def listings(db, monkeypatch, files, *, mixed=False):
    async with browser_connection(
        db, monkeypatch, SHIPMENTS, additional=file_operations(mixed)[1:]
    ) as (
        repo,
        svc,
        worker,
        installed,
        sid,
    ):
        key = tool_key(installed["id"], "lookup")
        source = Source()
        chosen = {key: installed["revision"]}
        local_key = None
        if mixed:
            local = await attach_desktop(svc, source, sid, dict(files)["shipments.csv"])
            local_key = tool_key(local["id"], "local_manifest")
            chosen[local_key] = local["revision"]
        selected = await svc.selection(OWNER, sid)
        await svc.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_revisions=chosen,
                purpose="Check file listing",
            ),
        )
        runtime = await svc.prepare(OWNER, sid)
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
            local_order = local_key if name == "shipments.csv" else None
            requested = await request_call(
                svc,
                sid,
                token,
                local_order or key,
                dict(order="ABC" if local_order else order),
            )
            call = await repo.capability_call(OWNER, requested["call_id"])
            args = (OWNER, sid, call["id"])
            with pytest.raises(NotFound):
                await inbox.inspect(svc, *args)
            assert (await svc.decide(OWNER, call["id"], approval(call)))[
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
