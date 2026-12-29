"""Actual persistence/HTTP: reviewed operations gate exposure, approval and dispatch."""

import json

import pytest
from httpx import ASGITransport, AsyncClient
from selection_fixture import selected_proofs
from sqlalchemy import text
from test_capabilities_db import OPERATION, OWNER, approval, prepared, service
from test_capability_routes_db import application
from test_method_capabilities_db import setup_method
from test_workbench_ledger_db import db as db
from tool_invocation_support import (
    ObservedCapabilityTransport,
    read_skill,
    request_call,
)

from app.domain.workbench.capabilities import CapabilityError, SelectionPut
from app.domain.workbench.projects import ExecutionScene
from app.domain.workbench.tool_operations import McpOperation
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes as routes


def restricted(*values):
    data = OPERATION.model_dump(mode="json")
    data["resources"][0]["allowed_values"] = list(values)
    return McpOperation.model_validate(data)


async def test_same_operation_name_and_account_label_do_not_transfer_between_providers(
    db,
):
    import mcp_services_fixture as directory
    from test_capabilities_db import body

    from app.domain.workbench.capabilities import tool_key
    from app.domain.workbench.errors import StaleStateVersion

    sid, original, key, token, remote = await prepared(db)
    other = directory.service(directory.RECORDS)
    policy = OPERATION.model_copy(update={"service_url": other.url})
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote, operations=(OPERATION, policy))
        second = await svc.library.create_connection(
            OWNER,
            body("other-provider").model_copy(update={"service_id": other.service_id}),
        )
        assert original["detail"]["account_label"] == second["detail"]["account_label"]
        other_key = tool_key(second["id"], policy.tool_name)
        view = await svc.choices.selection(OWNER, sid)
        assert view["tools"] == [key] and not view["issues"]
        args = {"to": "approved@example.test"}
        request = await request_call(svc, sid, token, key, args)
        call = await repo.capability_call(OWNER, request["call_id"])
        with pytest.raises(StaleStateVersion):
            await svc.choices.save_selection(
                OWNER,
                sid,
                SelectionPut(
                    revision=view["revision"],
                    tool_proofs={other_key: selected_proofs(view, key)[key]},
                ),
            )
        [active] = await svc.actions.calls(OWNER, sid)
        assert "accept" in active["business_decision"]["options"]
        chosen = await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=view["revision"],
                tool_proofs=selected_proofs(view, other_key),
                purpose="Review the other provider",
            ),
        )
        assert chosen["tools"] == [other_key] and not chosen["issues"]
        [prior] = await svc.actions.calls(OWNER, sid)
        assert prior["connection_id"] == original["id"]
        assert prior["business_decision"]["options"] == ["decline"]
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        await svc.actions.decide(OWNER, call["id"], approval(call, "decline"))
        runtime = await svc.turns.prepare(OWNER, sid)
        config = runtime["config"]["mcp_servers.sunmoon_capabilities"]
        assert (
            key not in config["enabled_tools"] and other_key in config["enabled_tools"]
        )
        fresh = config["http_headers"]["Authorization"].split()[1]
        next_request = await request_call(svc, sid, fresh, other_key, args)
        next_call = await repo.capability_call(OWNER, next_request["call_id"])
        assert next_call["status"] == "awaiting_approval" and not remote.calls
        assert next_call["connection_id"] == second["id"]
        assert next_call["digest"] != call["digest"]
        result = await svc.actions.decide(OWNER, next_call["id"], approval(next_call))
        assert result["status"] == "succeeded"
        assert [item[0] for item in remote.calls] == [other.url]


async def use_policy(db, sid, remote, policy):
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote, operations=(policy,))
        review = await svc.choices.selection(OWNER, sid)
        [key] = review["tools"]
        assert review["issues"] == [{"ref": key, "code": "operation_changed"}]
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=review["revision"],
                tool_proofs=selected_proofs(review, key),
                purpose=review["purpose"],
            ),
        )
        runtime = await svc.turns.prepare(OWNER, sid)
        return runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]


async def test_unreviewed_tool_is_retained_but_cannot_be_exposed_or_selected(db):
    sid, asset, key, token, remote = await prepared(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote, operations=())
        selection = await svc.choices.selection(OWNER, sid)
        assert selection["tools"] == [key]
        assert {"ref": key, "code": "operation_unavailable"} in selection["issues"]
        tool = selection["operation_accounts"][0]["tools"][0]
        assert tool["effect"] is None and tool["eligibility"] == "unverified"
        assert tool["selection_proof"] is None
        assert (await svc.repo.capability_assets(OWNER))[0]["id"] == asset["id"]
        with pytest.raises(CapabilityError, match="reviewed"):
            await svc.choices.save_selection(
                OWNER,
                sid,
                SelectionPut(
                    revision=selection["revision"],
                    tool_proofs={key: "f" * 64},
                ),
            )
        # Even a previously prepared scope cannot bypass a removed operator policy.
        with pytest.raises(CapabilityError, match="reviewed"):
            await request_call(svc, sid, token, key, {"to": "a@example.test"})
        assert await svc.actions.calls(OWNER, sid) == []
        runtime = await svc.turns.prepare(OWNER, sid)
        assert runtime["config"]["mcp_servers.sunmoon_capabilities"]["enabled"] is False
        assert "operation_unavailable" in str(runtime["inputs"])
        assert (await svc.choices.selection(OWNER, sid))["tools"] == [key]
        assert not remote.calls


async def test_policy_removal_is_honored_by_live_mcp_listing_and_skill_dependencies(db):
    sid, _, _, _, skill, _, key, token, remote = await setup_method(db)
    app = application(db, remote)

    async def dependency():
        async with db() as session:
            yield service(WorkbenchRepository(session), remote, operations=())

    app.dependency_overrides[routes.method_read_service] = dependency
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        listed = (
            await client.post(
                f"/api/mcp/capabilities/{sid}",
                headers={"Authorization": "Bearer " + token},
                json={"id": 1, "method": "tools/list"},
            )
        ).json()["result"]["tools"]
        assert key not in {t["name"] for t in listed}
        assert {t["name"] for t in listed} == {"skill_read", "skill_files"}
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote, operations=())
        read = await read_skill(
            svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"}
        )
        from app.application.workbench.resource_catalog import search
        from app.domain.workbench.resource_catalog import ResourceSearch

        [result_need] = read["connection_dependencies"]
        assert result_need["selected_tools"] == []
        assert result_need["status"] == "connection_inactive"
        result = await svc.library.installation(
            OWNER, "skill", skill["id"], skill["revision"]
        )
        [need] = result["asset"]["detail"]["dependency_status"]
        assert need["status"] == "connection_inactive"
        assert {c["status"] for c in need["candidates"]} == {"operation_unavailable"}
        assert not (await svc.library.installation(OWNER, "skill", None, None))[
            "requirements"
        ]
        page = await search(svc, OWNER, ResourceSearch.model_validate({}))
        notice = next(row for row in page.items if str(row.id) == skill["id"])
        assert notice.status == "missing_dependency" and notice.attention
        connections = [row for row in page.items if row.kind == "mcp" and row.account]
        assert connections and all(row.status == "no_operations" for row in connections)
        assert (await svc.choices.selection(OWNER, sid))["available_skills"][0][
            "detail"
        ]["dependency_status"] == [need]
        # Required method capabilities are not silently omitted as in ordinary chat.
        with pytest.raises(CapabilityError, match="need attention"):
            await svc.turns.prepare(OWNER, sid, scene=ExecutionScene.METHOD)
        assert not remote.calls


async def test_http_resource_ceiling_is_checked_before_approval_and_dispatch(db):
    sid, _, key, _, remote = await prepared(db)
    policy = restricted("approved@example.test")
    token = await use_policy(db, sid, remote, policy)
    app = application(db, remote)

    async def dependency():
        async with db() as session:
            yield service(WorkbenchRepository(session), remote, operations=(policy,))

    app.dependency_overrides[routes.service] = dependency
    app.dependency_overrides[routes.method_read_service] = dependency
    async with AsyncClient(
        transport=ObservedCapabilityTransport(app, db), base_url="http://testserver"
    ) as client:

        async def invoke(recipient):
            return (
                await client.post(
                    f"/api/mcp/capabilities/{sid}",
                    headers={"Authorization": "Bearer " + token},
                    json={
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": key, "arguments": {"to": recipient}},
                    },
                )
            ).json()

        rejected = await invoke("outsider@example.test")
        assert "error" in rejected and "outside" in str(rejected)
        assert (
            await client.get(f"/api/workbench/sessions/{sid}/capability-calls")
        ).json()["calls"] == []
        result = await invoke("approved@example.test")
        call_id = json.loads(result["result"]["content"][0]["text"])["call_id"]
        calls = (
            await client.get(f"/api/workbench/sessions/{sid}/capability-calls")
        ).json()["calls"]
        assert len(calls) == 1 and not remote.calls
        assert "operation" not in calls[0]["detail"]  # public contract unchanged
        done = await client.post(
            f"/api/workbench/capability-calls/{call_id}/decision",
            json=approval(calls[0]).model_dump(),
        )
        assert done.status_code == 200 and done.json()["status"] == "succeeded"
        assert remote.calls[0][3] == {"to": "approved@example.test"}
    async with db() as session:
        call = await WorkbenchRepository(session).capability_call(OWNER, call_id)
        assert call["detail"]["operation"] == policy.resolve(
            {"to": "approved@example.test"}
        )


@pytest.mark.parametrize("change", ["remove", "narrow", "broaden", "effect", "version"])
async def test_changed_policy_invalidates_prepared_scope_and_pending_approval(
    db, change
):
    sid, _, key, token, remote = await prepared(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "a@example.test"})
        call = await repo.capability_call(OWNER, staged["call_id"])
        if change == "remove":
            policies = ()
        elif change in ("narrow", "broaden"):
            policies = (
                restricted(
                    *(
                        ["b@example.test"]
                        if change == "narrow"
                        else ["a@example.test", "b@example.test"]
                    )
                ),
            )
        else:
            data = OPERATION.model_dump(mode="json")
            data[change] = "read" if change == "effect" else "2"
            policies = (McpOperation.model_validate(data),)
        changed = service(repo, remote, operations=policies)
        [original] = await svc.actions.calls(OWNER, sid, call["id"])
        assert "accept" in original["business_decision"]["options"]
        [unavailable] = await changed.actions.calls(OWNER, sid, call["id"])
        assert unavailable["business_decision"]["options"] == ["decline"]
        assert original["digest"] == unavailable["digest"]
        with pytest.raises(CapabilityError):
            await request_call(changed, sid, token, key, {"to": "a@example.test"})
        with pytest.raises(CapabilityError):
            await changed.actions.decide(OWNER, call["id"], approval(call))
        assert not remote.calls
        assert (await repo.capability_call(OWNER, call["id"]))[
            "status"
        ] == "awaiting_approval"
        # Policy withdrawal cannot prevent refusing an old request.
        assert (
            await changed.actions.decide(OWNER, call["id"], approval(call, "decline"))
        )["status"] == "declined"


async def test_missing_policy_evidence_is_not_reconstructed_for_old_approval(db):
    sid, _, key, token, remote = await prepared(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        staged = await request_call(svc, sid, token, key, {"to": "a@example.test"})
        call = await repo.capability_call(OWNER, staged["call_id"])
        async with repo.transaction():
            await session.execute(
                text(
                    "UPDATE workbench_calls SET detail=detail-'operation' WHERE id=:id"
                ),
                {"id": call["id"]},
            )
        with pytest.raises(CapabilityError, match="policy changed"):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert not remote.calls


async def test_reviewed_read_still_requires_user_approval_and_records_outbound_data(db):
    sid, _, key, _, remote = await prepared(db)
    data = OPERATION.model_dump(mode="json")
    data["effect"] = "read"
    policy = McpOperation.model_validate(data)
    token = await use_policy(db, sid, remote, policy)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote, operations=(policy,))
        staged = await request_call(svc, sid, token, key, {"to": "query@example.test"})
        assert staged["status"] == "awaiting_approval" and not remote.calls
        call = await repo.capability_call(OWNER, staged["call_id"])
        assert call["detail"]["operation"]["data_transfer"]["arguments_digest"]
