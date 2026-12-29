"""Original conversation, two accounts with identical names and an empty round."""

from uuid import uuid4

import pytest
from pydantic import ValidationError
from selection_fixture import selected_proofs
from test_capabilities_db import OWNER, Remote, body, service
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from tool_invocation_support import request_call
from turn_model_fixture import platform_turn

from app.application.workbench.session_service import SessionService
from app.domain.workbench.capabilities import SelectionPut, tool_key
from app.domain.workbench.errors import (
    Forbidden,
    IdempotencyConflict,
    StaleStateVersion,
)
from app.domain.workbench.message_resources import MessageResources
from app.infrastructure.workbench.repository import WorkbenchRepository


def test_explicit_empty_never_falls_back_to_defaults():
    assert MessageResources(mode="none").bind({}) == {"mode": "none"}
    for args in [
        {"mode": "none", "refs": ["tool"]},
        {"mode": "session", "refs": ["tool"]},
        {"mode": "only", "refs": []},
        {"mode": "only", "refs": ["x", "x"]},
        {"mode": "only", "refs": ["script:missing"]},
        {"mode": "only", "revision": True, "refs": ["tool"]},
    ]:
        with pytest.raises(ValidationError):
            MessageResources.model_validate(args)


async def accounts(repo, sid):
    remote = Remote()
    svc = service(repo, remote)
    keys = []
    for subject in ("alpha", "beta"):
        remote.subject = subject
        asset = await svc.library.create_connection(
            OWNER, body(subject).model_copy(update={"account_label": subject})
        )
        keys.append(tool_key(asset["id"], "send"))
    view = await svc.choices.selection(OWNER, sid)
    await svc.choices.save_selection(
        OWNER,
        sid,
        SelectionPut(
            revision=view["revision"],
            tool_proofs=selected_proofs(view, *keys),
            purpose="Send a notice",
        ),
    )
    return svc, keys, remote


async def test_subscription_may_repeat_but_authority_never_transfers(db):
    _, _, sid = await seed(db, kind="chat")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc, (a, b), remote = await accounts(repo, sid)
        selected = await repo.capability_selection(OWNER, sid)
        scopes = set()
        gateway = None
        for index, target in enumerate((a, a, b, None, a)):
            choice = (
                MessageResources(
                    mode="only", revision=selected["revision"], refs=(target,)
                )
                if target
                else MessageResources(mode="none")
            )
            result = await svc.turns.prepare(
                OWNER, sid, binding=choice.bind(selected), previous_gateway=gateway
            )
            config = result["config"]["mcp_servers.sunmoon_capabilities"]
            assert set(config["enabled_tools"]) == (
                {target, "action_result"} if target else set()
            )
            scope = result["scope_id"]
            assert scope not in scopes
            scopes.add(scope)
            previous = gateway
            gateway = (
                config["http_headers"].get("Authorization", "").removeprefix("Bearer ")
                or None
            )
            if index == 1:
                assert previous == gateway
            elif previous:
                with pytest.raises(Forbidden):
                    await svc.gateway.runtime(sid, previous)
            if target:
                with pytest.raises(Forbidden):
                    await request_call(
                        svc,
                        sid,
                        gateway,
                        a if target == b else b,
                        {"to": "someone"},
                        call_id=str(uuid4()),
                    )
            row = await repo.capability_selection(OWNER, sid)
            assert (
                row["detail"] == selected["detail"]
                and row["revision"] == selected["revision"]
            )
            assert set(row["runtime"]["tools"]) == ({target} if target else set())
            async with repo.transaction():
                turn = row["runtime"].get("turn_id") or str(uuid4())
                if not target:
                    await repo.capability_runtime_event(sid, scope, turn, started=True)
                await repo.capability_runtime_event(sid, scope, turn, started=False)
        assert not remote.calls


async def test_original_message_retains_scope_across_edit_and_conflicting_retry(db):
    _, _, sid = await seed(db, kind="work")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc, (a, b), remote = await accounts(repo, sid)
        turns = SessionService(repo)
        view = await svc.choices.selection(OWNER, sid)
        rev = view["revision"]
        choice = MessageResources(mode="only", revision=rev, refs=(a,))
        request = str(uuid4())
        with pytest.raises(StaleStateVersion):
            await platform_turn(
                turns,
                sid,
                OWNER,
                "notice",
                request,
                resources=MessageResources(
                    mode="only", revision=rev, refs=(str(uuid4()),)
                ),
            )
        _, receipt = await platform_turn(
            turns, sid, OWNER, "notice", request, resources=choice
        )
        _, again = await platform_turn(
            turns, sid, OWNER, "notice", request, resources=choice
        )
        assert again["command_id"] == receipt["command_id"] and again["_replay"]
        with pytest.raises(IdempotencyConflict):
            await platform_turn(
                turns,
                sid,
                OWNER,
                "notice",
                request,
                resources=MessageResources(mode="none"),
            )
        old = choice.bind(await repo.capability_selection(OWNER, sid))
        async with repo.transaction():
            await repo.capability_save_selection(OWNER, sid, rev, {"tools": [b]})
        with pytest.raises(StaleStateVersion):
            await svc.turns.prepare(OWNER, sid, binding=old)
        assert not remote.calls
