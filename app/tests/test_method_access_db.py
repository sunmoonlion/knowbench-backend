"""Actual method ledger, account binding and approval enforcement; no real send."""

from copy import deepcopy

import pytest
from method_access_support import ACCESS
from test_capabilities_db import OWNER, approval, service
from test_method_capabilities_db import setup_method
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.domain.workbench.capabilities import CapabilityError
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_method_scope_limits_real_approval_and_frozen_evidence(db):
    sid, _, _, _, _, _, key, token, remote = await setup_method(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        with pytest.raises(CapabilityError, match="confirmed method scope"):
            await request_call(svc, sid, token, key, {"to": "outside@example.test"})
        assert not await repo.capability_calls(OWNER, sid)
        assert not remote.calls
        staged = await request_call(svc, sid, token, key, {"to": "test@example.test"})
        call = await repo.capability_call(OWNER, staged["call_id"])
        assert (
            call["detail"]["access"]["requirement"]["requirement_id"]
            == "deliver-notice"
        )
        assert call["detail"]["access"]["requirement"]["resources"][0]["values"] == [
            "test@example.test"
        ]
        await svc.actions.decide(OWNER, call["id"], approval(call))
        assert len(remote.calls) == 1


async def test_missing_saved_confirmation_is_not_reconstructed_from_declaration(db):
    sid, _, _, _, _, _, _, _, remote = await setup_method(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        async with repo.transaction():
            selected = await repo.capability_selection(OWNER, sid, lock=True)
            from sqlalchemy import text

            context = selected["runtime"]["method"]["context"]
            await session.execute(
                text(
                    "UPDATE workbench_task_resource_decisions SET bindings=bindings #- ARRAY[cast(:c as text),'access'] WHERE task_id=:tid"
                ),
                {"c": context, "tid": selected["runtime"]["method"]["task_id"]},
            )
        view = await svc.choices.selection(OWNER, sid)
        assert any(i["code"] == "method_permission_unconfirmed" for i in view["issues"])
        with pytest.raises(CapabilityError):
            await svc.turns.prepare(OWNER, sid, scene="method")
        assert not remote.calls


async def test_method_cannot_bind_a_technical_tool_with_another_business_permission(db):
    access = deepcopy(ACCESS)
    access["capability_ref"] = "unrelated-mailbox-read"

    async def unavailable(svc, task_id):
        from app.application.workbench.resource_permissions import resource_page

        [request] = (await resource_page(svc, OWNER, task_id)).requests
        assert request.suggested is None
        assert request.paths[0].actions == ["refuse"]
        assert request.paths[0].status == "unavailable"
        assert not any(o.available for o in request.options if o.kind == "tool")
        assert not await svc.repo.resource_decisions(OWNER, task_id)

    with pytest.raises(CapabilityError, match="Decision is not available"):
        await setup_method(db, access=access, before_grant=unavailable)


async def test_changed_permission_invalidates_pending_approval_and_discovery(db):
    sid, _, _, _, _, _, key, token, remote = await setup_method(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "test@example.test"})
        call = await repo.capability_call(OWNER, staged["call_id"])
        async with repo.transaction():
            selected = await repo.capability_selection(OWNER, sid, lock=True)
            runtime = selected["runtime"]
            del runtime["tools"][key]["access"]
            await repo.capability_runtime(OWNER, sid, runtime)
        assert key not in svc.gateway.runtime_tools(runtime)
        with pytest.raises(
            CapabilityError, match="permission.*(changed|no longer covers)"
        ):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert (await repo.capability_call(OWNER, call["id"]))[
            "status"
        ] == "awaiting_approval"
        assert not remote.calls
        await svc.actions.decide(OWNER, call["id"], approval(call, decision="decline"))
