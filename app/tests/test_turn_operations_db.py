"""Only the acknowledged thread inventory can establish per-turn visibility."""

from unittest.mock import AsyncMock

import pytest
from selection_fixture import selected_proofs
from test_capabilities_db import OWNER, prepared, required_runtime, service
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.application.workbench.runtime_tools import mounted_session_tools
from app.domain.workbench.capabilities import SelectionPut
from app.domain.workbench.capability_contract import Selection
from app.domain.workbench.errors import Forbidden, StaleStateVersion
from app.infrastructure.workbench.repository import WorkbenchRepository


def server(*names):
    return {
        "name": "sunmoon_capabilities",
        "runtimeStatus": "connected",
        "tools": {str(i): {"name": name} for i, name in enumerate(names)},
    }


async def test_missing_approval_basis_is_never_rebuilt_from_the_current_policy(db):
    from sqlalchemy import text

    sid, _, key, _, remote = await prepared(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        async with repo.transaction():
            await session.execute(
                text("""UPDATE workbench_capability_selections
                    SET detail=detail-'operation_pins' WHERE session_id=:sid"""),
                {"sid": sid},
            )
        view = await svc.choices.selection(OWNER, sid)
        assert view["issues"] == [{"ref": key, "code": "operation_changed"}]
        await svc.turns.prepare(OWNER, sid)
        assert key not in (await required_runtime(repo, sid))["tools"]
        assert (
            "operation_pins"
            not in (await repo.capability_selection(OWNER, sid))["detail"]
        )
        assert not remote.calls


@pytest.mark.parametrize("change", ["scope", "effect", "version", "price"])
async def test_same_account_and_descriptor_cannot_rebind_an_existing_selection(
    db, change
):
    from test_capabilities_db import OPERATION

    from app.domain.workbench.tool_operations import FormalExecutionCost

    sid, _, key, _, remote = await prepared(db)
    updates = {
        "scope": {
            "resources": (
                OPERATION.resources[0].model_copy(update={"resource_role": "list"}),
            )
        },
        "effect": {"effect": "write"},
        "version": {"version": "v2"},
        "price": {
            "formal_execution_cost": FormalExecutionCost(
                incremental_cost="0",
                currency="CNY",
                evidence_reference="review-2026",
                evidence_digest="sha256:" + "a" * 64,
            )
        },
    }
    async with db() as session:
        repo = WorkbenchRepository(session)
        before = await service(repo, remote).choices.selection(OWNER, sid)
        replacement = OPERATION.model_copy(update=updates[change])
        svc = service(repo, remote, operations=(replacement,))
        after = await svc.choices.selection(OWNER, sid)
        assert (
            after["operation_accounts"][0]["revision"]
            == before["operation_accounts"][0]["revision"]
        )
        assert after["tools"] == [key]
        [operation] = after["operation_accounts"][0]["tools"]
        assert operation["operation_version"] == replacement.version
        assert operation["verified_zero_cost"] is (change == "price")
        assert after["issues"] == [{"ref": key, "code": "operation_changed"}]
        await svc.turns.prepare(OWNER, sid)
        assert key not in (await required_runtime(repo, sid))["tools"]
        with pytest.raises(StaleStateVersion):
            await svc.choices.save_selection(
                OWNER,
                sid,
                SelectionPut(
                    revision=before["revision"],
                    tool_proofs=selected_proofs(before, key),
                ),
            )
        confirmed = await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=after["revision"], tool_proofs=selected_proofs(after, key)
            ),
        )
        assert not confirmed["issues"]
        await svc.turns.prepare(OWNER, sid)
        active = await required_runtime(repo, sid)
        assert active["tools"][key]["operation_digest"] == replacement.policy_digest
        assert not remote.calls


@pytest.mark.parametrize(
    "reply",
    [
        {"data": [server("c_x")], "nextCursor": "stuck"},
        {"data": [server("c_x", "other")]},
        {"data": [server("c_x", "c_x")]},
        {"data": [server(), server("c_x")]},
        {"data": [dict(server("c_x"), toolsError="offline")]},
        {"data": [dict(server("c_x"), runtimeStatus="connecting")]},
        {"data": [dict(server("c_x"), name="another")]},
        {"data": [dict(server("c_x"), tools={"c_x": {}})]},
        {"data": [None]},
        {},
        TimeoutError(),
    ],
)
async def test_incomplete_or_surplus_inventory_cannot_establish_a_mount(reply):
    client = AsyncMock()
    if isinstance(reply, Exception):
        client.request.side_effect = reply
    else:
        client.request.return_value = reply
    assert await mounted_session_tools(client, "thread", ["c_x"]) is None


async def test_collects_the_target_thread_only_and_never_loads_while_browsing():
    client = AsyncMock()
    assert await mounted_session_tools(client, "thread", ["action_result"]) is None
    client.request.assert_not_called()
    client.request.side_effect = [
        {"data": [dict(server("c_x"), name="foreign")], "nextCursor": "more"},
        {"data": [server("c_y")]},
    ]
    assert await mounted_session_tools(client, "thread", ["c_x", "c_y"]) == ["c_y"]
    assert client.request.await_count == 2
    client.request.assert_awaited_with(
        "mcpServerStatus/list",
        {"threadId": "thread", "cursor": "more", "limit": 100},
        timeout=10,
    )


@pytest.mark.parametrize("kind", ["chat", "work"])
async def test_turn_keeps_original_revision_and_records_after_selection_changes(
    db, kind
):
    sid, asset, key, token, remote = await prepared(db, kind=kind)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        before = await svc.choices.selection(OWNER, sid)
        assert before["turn"] is None
        assert before["prepared_revision"] == before["revision"]
        runtime = await required_runtime(repo, sid)
        thread = "thread-" + sid
        async with repo.transaction():
            await repo.set_session_thread(sid, thread)
            await repo.capability_runtime_event(
                sid,
                runtime["scope_id"],
                "first",
                started=True,
                inventory={"thread_id": thread, "names": [key]},
            )
        view = await svc.choices.selection(OWNER, sid)
        Selection.model_validate(view)
        [entry] = view["turn"]["operations"]
        assert entry == {
            "connection_id": asset["id"],
            "revision": 1,
            "name": "send",
            "state": "available",
            "records": 0,
            "latest": None,
        }
        pending = await request_call(svc, sid, token, key, {"to": "test@example.test"})
        selected = await svc.choices.save_selection(
            OWNER, sid, SelectionPut(revision=view["revision"])
        )
        assert selected["revision"] == view["revision"] + 1 and not selected["tools"]
        assert selected["prepared_revision"] == view["revision"]
        assert selected["turn"]["turn_id"] == "first"
        [tracked] = selected["turn"]["operations"]
        assert tracked == dict(
            entry, state="blocked", records=1, latest=pending["call_id"]
        )
        with pytest.raises(Forbidden):
            await svc.gateway.runtime(sid, token)
        with pytest.raises(StaleStateVersion):
            await svc.choices.save_selection(
                OWNER,
                sid,
                SelectionPut(
                    revision=view["revision"], tool_proofs=selected_proofs(view, key)
                ),
            )
        async with repo.transaction():
            await repo.capability_runtime_event(sid, None, "first", started=False)
        assert (await svc.choices.selection(OWNER, sid))["turn"]["operations"][0][
            "state"
        ] == "closed"
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(selected, key),
            ),
        )
        second = await svc.turns.prepare(OWNER, sid)
        async with repo.transaction():
            await repo.capability_runtime_event(
                sid,
                second["scope_id"],
                "second",
                started=True,
                inventory={"thread_id": thread, "names": []},
            )
            await repo.capability_runtime_event(
                sid,
                runtime["scope_id"],
                "first",
                started=True,
                inventory={"thread_id": thread, "names": [key]},
            )
        next_view = await svc.choices.selection(OWNER, sid)
        assert next_view["turn"]["turn_id"] == "second"
        assert next_view["turn"]["operations"] == [dict(entry, state="missing")]
        assert not remote.calls


@pytest.mark.parametrize("thread", ["other", None, "original"])
async def test_inventory_cannot_transfer_across_threads_or_revoked_accounts(db, thread):
    sid, asset, key, _, remote = await prepared(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        runtime = await required_runtime(repo, sid)
        async with repo.transaction():
            await repo.set_session_thread(sid, "original")
            await repo.capability_runtime_event(
                sid,
                runtime["scope_id"],
                "live",
                started=True,
                inventory={"thread_id": thread, "names": [key]} if thread else None,
            )
            await repo.capability_update(
                OWNER,
                asset["id"],
                asset["revision"],
                status="disabled",
                detail=asset["detail"],
            )
        view = await svc.choices.selection(OWNER, sid)
        assert view["turn"]["operations"][0]["state"] == (
            "blocked" if thread == "original" else "unverified"
        )
        assert view["issues"] == [{"ref": key, "code": "connection_unavailable"}]
        await svc.turns.prepare(OWNER, sid)
        runtime = await required_runtime(repo, sid)
        assert key not in runtime["tools"]
        assert not remote.calls


async def test_old_page_cannot_rebind_a_revised_connection_with_the_same_native_name(
    db,
):
    from httpx import ASGITransport, AsyncClient
    from test_capability_routes_db import application

    sid, asset, key, _, remote = await prepared(db)
    app = application(db, remote)
    path = f"/api/workbench/sessions/{sid}/capabilities"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        first = (await http.get(path)).json()
        old = {
            "revision": first["revision"],
            "tool_proofs": selected_proofs(first, key),
        }
        for invalid in (
            {"tools": [key]},
            {"tool_revisions": {key: 1}},
            {"tool_proofs": {key: True}},
        ):
            bad = await http.put(path, json={"revision": first["revision"], **invalid})
            assert bad.status_code == 422
        async with db() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                await repo.capability_update(
                    OWNER,
                    asset["id"],
                    asset["revision"],
                    status="active",
                    detail={**asset["detail"], "account_label": "Updated account"},
                )
        assert (await http.put(path, json=old)).status_code == 409
        view = (await http.get(path)).json()
        assert view["revision"] == first["revision"]
        assert view["issues"] == [{"ref": key, "code": "revision_changed"}]
        new = {
            "revision": first["revision"],
            "tool_proofs": selected_proofs(view, key),
        }
        accepted = await http.put(path, json=new)
        assert accepted.status_code == 200 and not accepted.json()["issues"]
        assert (await http.put(path, json=new)).status_code == 409
        assert (await http.get(path)).json() == accepted.json()
        assert not remote.calls
