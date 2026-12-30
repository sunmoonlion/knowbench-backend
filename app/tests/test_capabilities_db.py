"""Real PostgreSQL: connection ownership, frozen selection, approval and crash receipts."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

import mcp_services_fixture as mcp_fixture
import pytest
from connection_change_fixture import confirm
from cryptography.fernet import Fernet
from operation_defaults_fixture import choose_defaults
from selection_fixture import selected_proofs
from skill_import_fixture import Example, decide_example, install_example
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import empty_db as empty_db
from tool_invocation_support import read_skill, request_call
from turn_model_fixture import platform_turn

from app.application.workbench.capabilities import Capabilities
from app.application.workbench.mcp_refresh import refresh
from app.domain.workbench.capabilities import (
    ActionDecision,
    CapabilityError,
    ConnectionCreate,
    SelectionPut,
    tool_key,
)
from app.domain.workbench.errors import (
    Forbidden,
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.mcp_refresh import RefreshRequest
from app.domain.workbench.projects import ExecutionScene
from app.domain.workbench.skill_installation import WrittenInput
from app.domain.workbench.tool_operations import McpOperation, ResourceBinding
from app.domain.workbench.tool_registry import ToolRegistration
from app.infrastructure.workbench.repository import WorkbenchRepository

URL = "https://tools.example.test/mcp"
SCHEMA = {
    "type": "object",
    "properties": {"to": {"type": "string"}},
    "required": ["to"],
    "additionalProperties": False,
}
TOOLS = [{"name": "send", "description": "Send a notice", "inputSchema": SCHEMA}]
CIPHER = Fernet(Fernet.generate_key())
OPERATION = McpOperation(
    service_url=URL,
    tool_name="send",
    descriptor_digest=ToolRegistration.discover("mcp", URL, TOOLS[0]).descriptor_digest,
    capability_ref="synthetic-mail",
    version="1",
    operation="send",
    effect="send",
    resources=(ResourceBinding(resource_role="recipient", argument_path=("to",)),),
)


class Remote:
    def __init__(self):
        self.calls = []
        self.tools = deepcopy(TOOLS)
        self.subject = "test-account"
        self.fail = False

    async def account(self, spec, token):
        assert spec.account_url == "https://tools.example.test/me"
        return {"sub": self.subject, "name": "Office"}

    async def discover(self, url, token, *, record_page=None):
        if record_page:
            await record_page(1, deepcopy(self.tools), None)
        return deepcopy(self.tools)

    @asynccontextmanager
    async def open_call(self, url, token):
        async def send(name, arguments):
            return await self.call(url, token, name, arguments)

        yield send

    async def call(self, url, token, name, arguments):
        self.calls.append((url, token, name, arguments))
        if self.fail:
            raise TimeoutError()
        return {"content": [{"type": "text", "text": "sent"}], "isError": False}


def service(repo, remote=None, *, operations=(OPERATION,)):
    return Capabilities(
        repo,
        remote or Remote(),
        CIPHER,
        runtime_url="http://api.test/api/mcp/capabilities",
        oauth_transport=remote,
        operations=operations,
    )


def body(key="create-connection-1", **changes):
    return ConnectionCreate(
        operation_id=uuid5(NAMESPACE_URL, key),
        name="Office mail",
        account_label="office@example.test",
        service_id=mcp_fixture.service(URL).service_id,
        service_revision=1,
        token="only-server-knows",
        auth="bearer",
        **changes,
    )


async def prepared(db, *, kind="work", result_recipient=None):
    _, _, sid = await seed(db, kind=kind)
    async with db() as s:
        repo = WorkbenchRepository(s)
        remote = Remote()
        svc = service(repo, remote)
        a = await svc.library.create_connection(OWNER, body())
        key = tool_key(a["id"], "send")
        selection = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selection["revision"],
                tool_proofs=selected_proofs(selection, key),
                purpose="Notify one recipient",
            ),
        )
        runtime = await svc.turns.prepare(OWNER, sid, result_recipient=result_recipient)
        assert runtime["config"]["mcp_servers.sunmoon_capabilities"]["enabled"] is True
        token = runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
    return sid, a, key, token, remote


async def required_runtime(repo: WorkbenchRepository, sid: str):
    selected = await repo.capability_runtime_by_session(sid)
    assert selected is not None
    return selected["runtime"]


def approval(call, decision: Literal["accept", "decline"] = "accept"):
    return ActionDecision(
        decision=decision,
        token=call["detail"]["approval_token"],
        subject_digest=call["digest"],
    )


async def test_connection_ownership_encryption_idempotence_and_defaults(db):
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        a = await svc.library.create_connection(OWNER, body())
        assert "secret" not in a and "only-server-knows" not in str(a)
        assert a["id"] == (await svc.library.create_connection(OWNER, body()))["id"]
        raw = await repo.capability_asset(OWNER, a["id"])
        assert (
            "secret" not in raw and "credential_ref" not in a and raw["credential_ref"]
        )
        sealed, _ = await repo.account_credential(OWNER, raw)
        assert "only-server-knows" not in sealed.ciphertext
        assert await svc.library.bearer(OWNER, raw) == "only-server-knows"
        with pytest.raises(NotFound):
            await repo.capability_asset(OTHER, a["id"])
        assert await svc.repo.capability_assets(OTHER) == []
        await choose_defaults(svc, OWNER, a)
    _, _, sid = await seed(db, operations=(OPERATION,))
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        selected = await svc.choices.selection(OWNER, sid)
        assert (
            selected["tools"] == [tool_key(a["id"], "send")]
            and selected["issues"] == []
        )
        changed = await choose_defaults(svc, OWNER, a, work=[])
        assert changed.revision == 2
        assert (await svc.choices.selection(OWNER, sid))["tools"] == selected["tools"]
        assert not (await svc.choices.selection(OWNER, sid))["issues"]
    _, _, later = await seed(db)
    async with db() as s:
        assert (await service(WorkbenchRepository(s)).choices.selection(OWNER, later))[
            "tools"
        ] == []


async def test_selection_conflicts_dependencies_disabled_revision_and_method_boundary(
    db,
):
    sid, a, key, token, remote = await prepared(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        skill = await install_example(
            svc,
            OWNER,
            Example(
                source=WrittenInput(kind="written", content="SKILL_SENTINEL"),
                name="notice",
                description="Notice",
                version="1",
                tool_requirements=[
                    dict(url=URL, name="send", purpose="Deliver a confirmed notice")
                ],
            ),
        )
        selection = await svc.choices.selection(OWNER, sid)
        selection = await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selection["revision"],
                skill_revisions={skill["id"]: skill["revision"]},
            ),
        )
        assert selection["skills"] == [skill["id"]] and selection["tools"] == []
        guide = await svc.turns.prepare(OWNER, sid)
        assert (
            key
            not in guide["config"]["mcp_servers.sunmoon_capabilities"]["enabled_tools"]
        )
        with pytest.raises(Forbidden):
            await svc.gateway.runtime(sid, token)
        assert not remote.calls
        selection = await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selection["revision"],
                tool_proofs=selected_proofs(selection, key),
                skill_revisions={skill["id"]: skill["revision"]},
            ),
        )
        result = await svc.turns.prepare(OWNER, sid)
        assert "SKILL_SENTINEL" not in str(
            result["inputs"]
        ) and "only-server-knows" not in str(result)
        assert "Notice" in str(result["inputs"])
        with pytest.raises(StaleStateVersion):
            await svc.choices.save_selection(
                OWNER, sid, SelectionPut(revision=selection["revision"] - 1)
            )
        frozen = await svc.turns.prepare(OWNER, sid, scene=ExecutionScene.METHOD)
        assert (
            frozen["inputs"] == []
            and frozen["config"]["mcp_servers.sunmoon_capabilities"]["enabled"] is False
        )
        await decide_example(svc, OWNER, skill["id"], "disable")
        degraded = await svc.turns.prepare(OWNER, sid)
        assert skill["id"] not in str(degraded["config"])
        assert "excluded from this turn" in str(degraded["inputs"])
        with pytest.raises(Forbidden):
            await svc.gateway.runtime(sid, token)


async def test_conflicting_tool_insert_rolls_back_new_approval(db, monkeypatch):
    sid, _, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        insert = repo.add_call

        async def competing_call(row):
            # Force the unique-key conflict after lookup and before INSERT.
            await insert({**row, "id": str(uuid4())})
            return await insert(row)

        monkeypatch.setattr(repo, "add_call", competing_call)
        with pytest.raises(IdempotencyConflict):
            await request_call(svc, sid, token, key, {"to": "reader@example.test"})
        assert remote.calls == []
        for table in ("workbench_interactions", "workbench_calls"):
            assert not await s.scalar(
                text(f"SELECT count(*) FROM {table} WHERE session_id=:sid"),
                {"sid": sid},
            )


async def test_approval_exact_once_replay_and_owner(db):
    sid, a, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        requested = await request_call(
            svc, sid, token, key, {"to": "reader@example.test"}
        )
        assert not remote.calls
        same = await request_call(svc, sid, token, key, {"to": "reader@example.test"})
        assert same["call_id"] == requested["call_id"]
        call = await repo.capability_call(OWNER, requested["call_id"])
        assert call["detail"]["account_label"] == "office@example.test"
        with pytest.raises(NotFound):
            await svc.actions.decide(OTHER, call["id"], approval(call))
        with pytest.raises(Forbidden):
            await svc.actions.decide(
                OWNER,
                call["id"],
                approval(call).model_copy(update={"subject_digest": "0" * 64}),
            )
        done = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert done["status"] == "succeeded" and len(remote.calls) == 1
        assert remote.calls[0][1] == "only-server-knows"
        await svc.actions.decide(OWNER, call["id"], approval(call))
        assert len(remote.calls) == 1


async def test_revocation_after_prompt_rejects_call_and_does_not_resend(db):
    sid, a, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        request = await request_call(svc, sid, token, key, {"to": "r@example.test"})
        call = await repo.capability_call(OWNER, request["call_id"])
        await confirm(svc, OWNER, a["id"], "disconnect", 1)
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        with pytest.raises(CapabilityError):
            await request_call(svc, sid, token, key, {"to": "other@example.test"})
        assert (
            not remote.calls
            and (await repo.capability_asset(OWNER, a["id"]))["credential_ref"] is None
        )
        assert (await svc.actions.decide(OWNER, call["id"], approval(call, "decline")))[
            "status"
        ] == "declined"


async def test_timeout_and_crash_are_unknown_never_retried(db):
    sid, a, key, token, remote = await prepared(db)
    remote.fail = True
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        req = await request_call(svc, sid, token, key, {"to": "r@example.test"})
        call = await repo.capability_call(OWNER, req["call_id"])
        assert (await svc.actions.decide(OWNER, call["id"], approval(call)))[
            "status"
        ] == "unknown"
        await svc.actions.decide(OWNER, call["id"], approval(call))
        assert len(remote.calls) == 1
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_calls SET status='dispatching', updated_at=now()-interval '3 minutes' WHERE id=:id"
                ),
                {"id": call["id"]},
            )
        from call_receipt_support import scan

        assert (await svc.actions.calls(OWNER, sid))[0]["status"] == "dispatching"
        await scan(db)
        recovered = await svc.actions.calls(OWNER, sid)
        assert recovered[0]["status"] == "unknown" and len(remote.calls) == 1


@pytest.mark.parametrize(
    ("outcome", "status", "dispatches"),
    [
        ("handshake_timeout", "failed", 0),
        ("connect_timeout", "failed", 1),
        ("read_timeout", "unknown", 1),
        ("connection_lost", "unknown", 1),
        ("write_error", "unknown", 1),
        ("http_error", "unknown", 1),
        ("oversize", "unknown", 1),
        ("malformed", "unknown", 1),
        ("wrong_id", "unknown", 1),
        ("wrong_protocol", "unknown", 1),
        ("missing_content", "unknown", 1),
        ("bad_block", "unknown", 1),
        ("bad_flag", "unknown", 1),
        ("ambiguous", "unknown", 1),
        ("broken_event", "unknown", 1),
        ("protocol_error", "failed", 1),
        ("tool_error", "failed", 1),
        ("success", "succeeded", 1),
    ],
)
async def test_real_mcp_adapter_outcomes_are_recorded_without_retry(
    db, monkeypatch, outcome, status, dispatches
):
    from capability_transport_support import transport_remote

    sid, _, key, token, _ = await prepared(db)
    remote, calls = transport_remote(monkeypatch, URL, outcome)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        requested = await request_call(
            svc, sid, token, key, {"to": "reader@example.test"}
        )
        call = await repo.capability_call(OWNER, requested["call_id"])
        result = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert result["status"] == status
        assert (await repo.capability_call(OWNER, call["id"]))["status"] == status
        assert (await svc.actions.decide(OWNER, call["id"], approval(call)))[
            "status"
        ] == status
        assert len(calls) == dispatches


async def test_disconnected_identity_cannot_be_revived_by_replacing_a_credential(db):
    from app.domain.workbench.capabilities import ConnectionRenew

    _, asset, _, _, remote = await prepared(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote)
        prior = await confirm(svc, OWNER, asset["id"], "disconnect", 1)
        from unittest.mock import AsyncMock

        remote.discover = AsyncMock(wraps=remote.discover)
        with pytest.raises(CapabilityError, match="new connection"):
            await svc.library.renew(
                OWNER,
                asset["id"],
                ConnectionRenew(
                    operation_id=uuid4(),
                    revision=prior.publication_revision,
                    token="replacement",
                ),
            )
        remote.discover.assert_not_awaited()
        old = await svc.repo.capability_asset(OWNER, asset["id"])
        assert old["status"] == "disconnected" and old["credential_ref"] is None
        assert old["revision"] == prior.publication_revision
        fresh = await svc.library.create_connection(
            OWNER, body("create-new-connection")
        )
        assert fresh["id"] != asset["id"] and fresh["revision"] == 1


@pytest.mark.parametrize("change", ["refresh", "renew", "disable_enable"])
async def test_changed_connection_does_not_block_chat_or_reuse_old_approval(
    db, change, monkeypatch
):
    if change == "renew":
        await mcp_fixture.enable_identity(db, monkeypatch)
    from app.domain.workbench.capabilities import ConnectionRenew

    sid, asset, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        requested = await request_call(
            svc, sid, token, key, {"to": "reader@example.test"}
        )
        call = await repo.capability_call(OWNER, requested["call_id"])
        if change == "renew":
            await svc.library.renew(
                OWNER,
                asset["id"],
                ConnectionRenew(operation_id=uuid4(), revision=1, token="replacement"),
            )
        elif change == "disable_enable":
            await choose_defaults(svc, OWNER, asset)
            disabled = await confirm(svc, OWNER, asset["id"], "pause", 1)
            assert disabled.status == "disabled"
            assert not (await repo.connection_defaults(OWNER))[asset["id"]]["choices"]
            enabled = await confirm(svc, OWNER, asset["id"], "resume", 2)
            assert enabled.status == "active"
            assert not (await repo.connection_defaults(OWNER))[asset["id"]]["choices"]
        else:
            remote.tools[0]["description"] += "changed"
            await refresh(
                svc,
                OWNER,
                asset["id"],
                RefreshRequest(operation_id=uuid4(), revision=1),
            )
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        result = await svc.turns.prepare(OWNER, sid)
        assert result["config"]["mcp_servers.sunmoon_capabilities"]["enabled"] is False
        assert "excluded from this turn" in str(result["inputs"])
        selected = await svc.choices.selection(OWNER, sid)
        assert selected["tools"] == [key]  # User's intent remains visible for review.
        assert any(issue["code"] == "revision_changed" for issue in selected["issues"])
        assert not remote.calls


async def test_dedupe_is_not_limited_to_latest_100_and_expiry(db):
    sid, a, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        first = await request_call(svc, sid, token, key, {"to": "first@example.test"})
        for i in range(101):
            await request_call(svc, sid, token, key, {"to": f"{i}@example.test"})
        assert (await request_call(svc, sid, token, key, {"to": "first@example.test"}))[
            "call_id"
        ] == first["call_id"]
        assert (
            await s.execute(
                text("SELECT count(*) FROM workbench_interactions WHERE session_id=:s"),
                {"s": sid},
            )
        ).scalar() == 102
        async with repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_interactions SET expires_at=now()-interval '1 minute' WHERE session_id=:s"
                ),
                {"s": sid},
            )
        from call_receipt_support import scan

        page = await svc.actions.calls(OWNER, sid)
        assert len(page) == 100 and all(row["status"] == "expired" for row in page)
        assert (await repo.capability_call(OWNER, first["call_id"]))[
            "status"
        ] == "awaiting_approval"
        await scan(db)
        assert (await repo.capability_call(OWNER, first["call_id"]))[
            "status"
        ] == "expired"
        statuses = await s.execute(
            text(
                "SELECT status, count(*) FROM workbench_calls "
                "WHERE session_id=:sid AND origin='managed' GROUP BY status"
            ),
            {"sid": sid},
        )
        assert statuses.all() == [("expired", 102)]
        assert not remote.calls


async def test_parallel_approval_dispatches_only_once_and_session_cleanup(db):
    sid, a, key, token, remote = await prepared(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote)
        req = await request_call(svc, sid, token, key, {"to": "r@example.test"})
        call = await svc.repo.capability_call(OWNER, req["call_id"])

    async def decide():
        async with db() as s:
            return await service(WorkbenchRepository(s), remote).actions.decide(
                OWNER, call["id"], approval(call)
            )

    await asyncio.gather(decide(), decide())
    assert len(remote.calls) == 1
    async with db() as s:
        repo = WorkbenchRepository(s)
        from call_receipt_support import trial

        await trial(repo, sid)
        async with repo.transaction():
            await repo.purge_test_run(sid)
        assert not await repo.capability_runtime_by_session(sid)


async def test_prepare_rechecks_asset_after_preflight_and_blocks_schema_refresh(db):
    sid, a, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        original = svc.choices.selection

        async def race(owner, session_id):
            view = await original(owner, session_id)
            await confirm(svc, owner, a["id"], "pause", 1)
            return view

        svc.choices.selection = race
        result = await svc.turns.prepare(OWNER, sid)
        assert result["config"]["mcp_servers.sunmoon_capabilities"]["enabled"] is False
        assert (await required_runtime(repo, sid))["status"] == "prepared"
        # The old token still cannot stage a call to a now-disabled connection.
        with pytest.raises(Forbidden):
            await request_call(svc, sid, token, key, {"to": "reader@example.test"})


async def test_renew_requires_reconfirmation_and_completed_scope_cannot_stage_calls(
    db, monkeypatch
):
    await mcp_fixture.enable_identity(db, monkeypatch)
    from app.domain.workbench.capabilities import ConnectionRenew

    sid, a, key, token, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        renewed = await svc.library.renew(
            OWNER,
            a["id"],
            ConnectionRenew(
                operation_id=uuid4(), revision=1, token="replacement-only-server"
            ),
        )
        assert renewed["revision"] == 2 and "replacement-only-server" not in str(
            renewed
        )
        assert (await svc.choices.selection(OWNER, sid))["issues"][0][
            "code"
        ] == "revision_changed"
        with pytest.raises(CapabilityError):
            await request_call(svc, sid, token, key, {"to": "reader@example.test"})
        async with repo.transaction():
            runtime = await required_runtime(repo, sid)
            runtime["status"] = "completed"
            await repo.capability_runtime(OWNER, sid, runtime)
        with pytest.raises(Forbidden):
            await svc.gateway.runtime(sid, token)


async def test_late_turn_events_cannot_overwrite_new_scope(db):
    sid, _, _, _, _ = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        old = await required_runtime(repo, sid)
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.capability_runtime_event(
                sid, old["scope_id"], "turn-old", started=True
            )
    async with db() as s:
        repo = WorkbenchRepository(s)
        await service(repo).turns.prepare(OWNER, sid)
        current = await required_runtime(repo, sid)
        assert current["scope_id"] != old["scope_id"]
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.capability_runtime_event(
                sid, old["scope_id"], "turn-old", started=False
            )
            await repo.capability_runtime_event(
                sid, old["scope_id"], "turn-old", started=True
            )
        assert (await required_runtime(repo, sid)) == current


@pytest.mark.parametrize("event", ["completed", "takeover", "reconnected"])
@pytest.mark.parametrize("already_completed", [False, True])
async def test_new_runner_closes_persisted_scope_without_in_memory_scope(
    db, event, already_completed
):
    from app.application.workbench.runner import SandboxLink
    from app.bootstrap.workbench import build_runner
    from app.infrastructure.workbench.publisher import RedisPublisher

    sid, _, key, _, remote = await prepared(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        skill = await install_example(
            svc,
            OWNER,
            Example(
                source=WrittenInput(
                    kind="written", content="BODY_MUST_NOT_BE_READ_AFTER_COMPLETION"
                ),
                name="restart",
                description="Restart fixture",
                version="1",
            ),
        )
        selected = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(selected, key),
                skill_revisions={skill["id"]: skill["revision"]},
            ),
        )
        prepared_scope = await svc.turns.prepare(OWNER, sid)
        token = prepared_scope["config"]["mcp_servers.sunmoon_capabilities"][
            "http_headers"
        ]["Authorization"].split()[1]
        async with repo.transaction():
            await repo.set_session_thread(sid, "restart-thread")
            await repo.capability_runtime_event(
                sid, prepared_scope["scope_id"], "old-turn", started=True
            )
        request = await request_call(
            svc, sid, token, key, {"to": "reader@example.test"}
        )
        call = await repo.capability_call(OWNER, request["call_id"])
        sandbox_id = str((await repo.get_session(sid))["sandbox_id"])
        assert await read_skill(
            svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
        )
        if already_completed:
            async with repo.transaction():
                await repo.capability_runtime_event(
                    sid, prepared_scope["scope_id"], "old-turn", started=False
                )

    runner = build_runner(
        db, publisher=RedisPublisher(None, "test"), runner_id="restarted-runner"
    )
    link = SandboxLink(runner, {"id": sandbox_id, "owner_actor_id": OWNER})
    assert link.capability_scopes == {}
    if event == "completed":
        await link.on_notification(
            "turn/completed",
            {
                "threadId": "restart-thread",
                "turn": {"id": "old-turn", "status": "completed"},
            },
        )
    elif event == "takeover":
        async with runner.stores() as repo, repo.transaction():
            await runner._take_over(repo, sandbox_id)
    else:
        async with runner.stores() as repo, repo.transaction():
            await repo.enqueue_command(
                session_id=sid,
                sandbox_id=sandbox_id,
                kind="session.start_thread",
                payload={},
            )
            assert sandbox_id in await repo.acquire_leases(
                runner_id=runner.runner_id, ttl_seconds=60
            )
            generation = await repo.sandbox_generation(
                sandbox_id, runner_id=runner.runner_id
            )
        assert await runner.start_channel(sandbox_id, generation) == generation
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        assert (await required_runtime(repo, sid))["status"] == "completed"
        with pytest.raises(Forbidden):
            await read_skill(
                svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
            )
        with pytest.raises(Forbidden):
            await request_call(svc, sid, token, key, {"to": "another@example.test"})
        if event != "completed":
            with pytest.raises(CapabilityError):
                await svc.actions.decide(OWNER, call["id"], approval(call))
            assert not remote.calls
        else:
            # Normal completion permits the user to approve the already-staged
            # exact operation until its original deadline, without a reconnect.
            assert (await svc.actions.decide(OWNER, call["id"], approval(call)))[
                "status"
            ] == "succeeded"
            assert len(remote.calls) == 1
        # Present the old link's credential even on takeover. Only a normal
        # completion on the same connection may reuse it.
        next_scope = await svc.turns.prepare(OWNER, sid, previous_gateway=token)
        header = next_scope["config"]["mcp_servers.sunmoon_capabilities"][
            "http_headers"
        ]["Authorization"]
        assert (header == "Bearer " + token) is (event == "completed")
        if event != "completed":
            with pytest.raises(Forbidden):
                await svc.gateway.runtime(sid, token)


async def test_migration_down_up_preserves_existing_sessions(empty_db):
    db = empty_db
    import importlib.util
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    _, _, sid = await seed(db)
    directory = Path(__file__).resolve().parents[1] / "alembic/versions"  # noqa: ASYNC240
    revisions = []
    for path in sorted(directory.glob("20*.py")):
        if path.name < "20261114_0041":
            continue
        spec = importlib.util.spec_from_file_location(path.stem, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        revisions.append(module)
    async with db() as s:
        conn = await s.connection()

        # Restore a pre-discovery empty conversation. A new pinned snapshot must not be downgraded.
        await s.execute(
            text(
                "UPDATE workbench_capability_selections SET detail=detail-'skill_snapshot' WHERE session_id=:s"
            ),
            {"s": sid},
        )

        def cycle(sync):
            with Operations.context(MigrationContext.configure(sync)):
                for revision in reversed(revisions):
                    revision.downgrade()
                assert sync.execute(
                    text("SELECT id FROM workbench_sessions WHERE id=:s"), {"s": sid}
                ).scalar()
                for revision in revisions:
                    revision.upgrade()

        await conn.run_sync(cycle)
        await s.commit()
        selected = await service(WorkbenchRepository(s)).choices.selection(OWNER, sid)
        assert selected["tools"] == [] and selected["skills"] == []


async def test_method_panel_projects_frozen_tools_without_chat_authority(db):
    from test_workbench_ledger_db import handover

    from app.application.workbench.ledger import Ledger

    sid, _, key, _, _ = await prepared(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER)
        projection = await service(repo).choices.selection(OWNER, sid)
        assert not projection["editable"] and projection["method"] is not None
        assert projection["tools"] == [] and projection["skills"] == []
        assert projection["method"]["managed_bindings_supported"] is True
        assert projection["method"]["requirements"] == {"tools": [], "skills": []}
        assert projection["preparation"] == "method_managed"
        assert key not in projection["method"]["declared_tools"]


async def test_data_plan_panel_lists_the_tools_available_in_that_step(db):
    from test_method_tools_db import context

    _, sid, _, _, attempt = await context(db, planning=True)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await session.execute(
                text("UPDATE workbench_attempts SET step_id='data-plan' WHERE id=:id"),
                {"id": attempt},
            )
        method = (await service(repo).choices.selection(OWNER, sid))["method"]
        assert method["step_id"] == "data-plan"
        assert method["declared_tools"] == [
            "describe_items",
            "discover_source_tools",
            "find_subject",
            "request_data",
        ]


async def _dispatch_request(repo, sid, scope):
    from app.application.workbench.session_service import SessionService

    _, receipt = await platform_turn(
        SessionService(repo), sid, OWNER, "question", "bound-request"
    )
    async with repo.transaction():
        await repo.acquire_leases(runner_id="capability-test", ttl_seconds=30)
        commands = await repo.claim_commands(claimed_by="capability-test")
        cmd = next(c for c in commands if c["id"] == receipt["command_id"])
        await repo.require_dispatch(cmd, begin=True, scope=scope)
        return cmd


async def test_stable_gateway_does_not_renew_pending_approval_or_cancelled_turn(db):
    from tool_invocation_support import observe_capability_call

    from app.application.workbench.session_service import SessionService
    from app.domain.workbench.errors import RecordsRefused

    sid, _, key, gateway, remote = await prepared(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        args = {"to": "person@example.test"}
        meta = await observe_capability_call(svc, sid, key, args)
        pending = await svc.actions.request_call(sid, gateway, key, args, meta=meta)
        call = await repo.capability_call(OWNER, pending["call_id"])
        # Stop has been accepted, but the provider has not consumed its command.
        current_scope = await required_runtime(repo, sid)
        cmd = await _dispatch_request(repo, sid, current_scope["scope_id"])
        async with repo.transaction():
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={
                    "request_id": "bound-request",
                    "command_id": cmd["id"],
                    "thread_id": meta["threadId"],
                    "turn": {"id": current_scope["turn_id"]},
                },
            )
        await SessionService(repo).interrupt_user_turn(
            sid,
            OWNER,
            current_scope["turn_id"],
            request_id="bound-request",
            operation_id=str(uuid4()),
        )
        with pytest.raises(Forbidden):
            await svc.actions.request_call(sid, gateway, key, args, meta=meta)
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, call["id"], approval(call))

        next_turn = await svc.turns.prepare(OWNER, sid, previous_gateway=gateway)
        assert (
            next_turn["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
                "Authorization"
            ]
            == "Bearer " + gateway
        )
        current = await observe_capability_call(svc, sid, key, args)
        with pytest.raises(Forbidden, match="another execution turn"):
            await svc.actions.request_call(sid, gateway, key, args, meta=meta)
        with pytest.raises(RecordsRefused):
            await svc.actions.request_call(sid, gateway, key, args)
        assert (await svc.actions.request_call(sid, gateway, key, args, meta=current))[
            "call_id"
        ] != call["id"]
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert not remote.calls


@pytest.mark.parametrize("requested", ["starting-turn", "earlier-turn"])
async def test_interrupt_before_ack_only_revokes_matching_turn(db, requested):
    from app.application.workbench.session_service import SessionService

    sid, _, _, gateway, _ = await prepared(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        scope = (await required_runtime(repo, sid))["scope_id"]
        await _dispatch_request(
            repo, sid, scope if requested == "starting-turn" else "different-scope"
        )
        await SessionService(repo).interrupt_user_turn(
            sid, OWNER, None, request_id="bound-request", operation_id=str(uuid4())
        )
        async with repo.transaction():
            await repo.capability_runtime_event(
                sid, scope, "starting-turn", started=True
            )
        if requested == "starting-turn":
            with pytest.raises(Forbidden):
                await service(repo).gateway.runtime(sid, gateway)
        else:
            assert (await service(repo).gateway.runtime(sid, gateway))["runtime"][
                "turn_id"
            ] == "starting-turn"


async def test_changed_return_schema_revokes_prior_effect_and_default(db):
    remote = Remote()
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote)
        asset = await svc.library.create_connection(OWNER, body())
        key = tool_key(asset["id"], "send")
        original = await svc.library.installation(OWNER, "connection", asset["id"], 1)
        facts = original["operation_evidence"][key]
        assert facts["effect"] == "send" and facts["eligibility"] == "active"
        await choose_defaults(svc, OWNER, asset, work=[key])
        remote.tools[0].update(
            outputSchema={"type": "object"}, annotations={"readOnlyHint": True}
        )
        await refresh(
            svc, OWNER, asset["id"], RefreshRequest(operation_id=uuid4(), revision=1)
        )
        changed = await svc.library.installation(OWNER, "connection", asset["id"], 2)
        current = changed["operation_evidence"][key]
        assert current["effect"] is None and current["eligibility"] == "held"
        assert changed["refresh"].changes[0].fields == ["outputSchema"]
        assert current["descriptor_digest"] != facts["descriptor_digest"]
        tool = changed["asset"]["detail"]["tools"][0]
        assert tool["outputSchema"] == {"type": "object"} and "annotations" not in tool
        _, _, sid = await seed(db, operations=(OPERATION,))
        check = await svc.choices.selection(OWNER, sid)
        assert not check["tools"]
        assert {"ref": asset["id"], "code": "default_operation_changed"} in check[
            "issues"
        ]
        assert not remote.calls


async def test_another_users_runtime_cannot_reveal_or_seed_a_turn_selection(db):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.capability_runtime(OWNER, sid, {"status": "applied"})
        assert await repo.capability_context_exists(OWNER, sid)
        assert not await repo.capability_context_exists(OTHER, sid)
        with pytest.raises(NotFound):
            await repo.capability_selection(OTHER, sid)
        with pytest.raises(NotFound):
            async with repo.transaction():
                await repo.capability_initialize(OTHER, sid, "internal")
        assert (await repo.capability_selection(OWNER, sid))["runtime"] == {
            "status": "applied"
        }
