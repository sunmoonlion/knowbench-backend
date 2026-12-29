"""C4 against migrated PostgreSQL and the ordinary request/approval/dispatch path."""

import asyncio
import base64
import hashlib
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from uuid import uuid4

import pytest
from connection_change_fixture import confirm
from resource_support import decide_current
from selection_fixture import selected_proofs
from sqlalchemy import text
from test_capabilities_db import (
    OPERATION,
    OTHER,
    OWNER,
    URL,
    Remote,
    approval,
    body,
    service,
)
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from tool_invocation_support import recover_approved, request_call

from app.application.workbench.read_approvals import (
    read_approval,
    read_withdrawal,
    withdraw_read,
)
from app.domain.workbench.capabilities import (
    CapabilityError,
    SelectionPut,
    tool_key,
)
from app.domain.workbench.errors import (
    Forbidden,
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.read_approvals import ReadWithdrawal
from app.domain.workbench.tool_operations import McpOperation, ResourceBinding
from app.domain.workbench.tool_registry import ToolRegistration
from app.infrastructure.workbench.repository import WorkbenchRepository


async def stop_read(svc, owner, grant):
    preview = await read_approval(svc.repo, owner, grant)
    return await withdraw_read(
        svc,
        owner,
        grant,
        ReadWithdrawal(operation_id=uuid4(), revision=preview.revision),
    )


READ = {
    "name": "read_record",
    "description": "Read one record",
    "inputSchema": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "view": {"type": "string"}},
        "required": ["id"],
        "additionalProperties": False,
    },
}
SEND = {
    "name": "send",
    "description": "Send a message",
    "inputSchema": {
        "type": "object",
        "properties": {
            "to": {"type": "string"},
            "body": {"type": "string"},
            "attachments": {"type": "array"},
        },
        "required": ["to", "body", "attachments"],
        "additionalProperties": False,
    },
}


class Records(Remote):
    def __init__(self):
        super().__init__()
        self.tools = [READ, SEND]
        self.before_dispatch: Callable[[], Awaitable[None]] | None = None
        self.after_dispatch: Callable[[], Awaitable[None]] | None = None
        self.wrong_result = False

    @asynccontextmanager
    async def open_call(self, url, token):
        if self.before_dispatch:
            await self.before_dispatch()
        async with super().open_call(url, token) as send:
            yield send

    async def call(self, url, token, name, arguments):
        self.calls.append((name, deepcopy(arguments)))
        if self.after_dispatch:
            await self.after_dispatch()
        if name == "send":
            return {"content": []}
        return {
            "structuredContent": {
                "id": "other" if self.wrong_result else arguments["id"],
                "value": 10,
                "other_account": "unapproved",
            },
            "content": [{"type": "text", "text": "untagged private data"}],
            "extra": "unapproved",
        }


def policy(tool, **overrides):
    common = OPERATION.model_dump()
    common.update(
        tool_name=tool["name"],
        descriptor_digest=ToolRegistration.discover("mcp", URL, tool).descriptor_digest,
    )
    return McpOperation.model_validate(common | overrides)


READ_POLICY = policy(
    READ,
    operation="read",
    effect="read",
    resources=[ResourceBinding(resource_role="record", argument_path=("id",))],
    read_result_id_field="id",
    read_result_fields=("value",),
)
SEND_POLICY = policy(SEND, inline_attachments_field="attachments")


async def setup(
    db,
    remote,
    tool,
    *,
    policies=(READ_POLICY, SEND_POLICY),
    purpose="Read the quarterly report",
):
    _, _, sid = await seed(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote, operations=policies)
        a = await svc.library.create_connection(OWNER, body())
        key = tool_key(a["id"], tool["name"])
        current = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=current["revision"],
                tool_proofs=selected_proofs(current, key),
                purpose=purpose,
            ),
        )
        run = await svc.turns.prepare(OWNER, sid)
        token = run["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
    return sid, a, key, token


async def prompt(svc, sid, token, key, args, identifier):
    result = await request_call(svc, sid, token, key, args, call_id=identifier)
    assert result["status"] == "awaiting_approval", result
    return await svc.repo.capability_call(OWNER, result["call_id"])


async def test_reuse_is_per_exact_arguments_owner_and_selection_and_is_revocable(db):
    remote = Records()
    sid, asset, key, token = await setup(db, remote, READ)
    async with db() as session:
        svc = service(WorkbenchRepository(session), remote, operations=(READ_POLICY,))
        args = {"id": "report", "view": "summary"}
        first = await prompt(svc, sid, token, key, args, "first")
        granted = await svc.actions.decide(
            OWNER,
            first["id"],
            approval(first).model_copy(update={"remember_read": True}),
        )
        assert granted["detail"]["approval"]["granted"]
        assert first["task_id"] is None and len(remote.calls) == 1
        repeat = await request_call(svc, sid, token, key, args, call_id="repeat")
        assert (
            repeat["status"] == "succeeded"
            and "untagged" not in str(repeat)
            and "unapproved" not in str(repeat)
        )
        new = await svc.repo.capability_call(OWNER, repeat["call_id"])
        assert (
            new["detail"]["read_approval_id"] == first["id"]
            and new["interaction_id"] is None
            and new["task_id"] is None
        )
        assert (await request_call(svc, sid, token, key, args, call_id="repeat"))[
            "call_id"
        ] == repeat["call_id"]
        assert len(remote.calls) == 2
        await prompt(
            svc,
            sid,
            token,
            key,
            {"id": "else", "view": "summary"},
            "different-resource",
        )
        await prompt(
            svc, sid, token, key, {"id": "report", "view": "full"}, "different-outbound"
        )
        with pytest.raises(NotFound):
            await stop_read(svc, OTHER, first["id"])
        revoked = await stop_read(svc, OWNER, first["id"])
        assert str(revoked.approval_id) == first["id"]
        assert (await read_approval(svc.repo, OWNER, first["id"])).receipt == revoked
        for original in (first, new):
            with pytest.raises(Forbidden):
                await svc.actions.method_call_result(sid, token, original["id"])
        with pytest.raises(Forbidden):
            await request_call(svc, sid, token, key, args, call_id="repeat")
        await prompt(svc, sid, token, key, args, "after-revocation")
        assert len(remote.calls) == 2


@pytest.mark.parametrize(
    "change", ["expiry", "selection", "connection", "wrong_result", "test_once"]
)
async def test_read_scope_cannot_outlive_or_expand_its_authority(db, change):
    remote = Records()
    sid, asset, key, token = await setup(db, remote, READ)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        args = {"id": "a"}
        first = await prompt(svc, sid, token, key, args, "first")
        await svc.actions.decide(
            OWNER,
            first["id"],
            approval(first).model_copy(update={"remember_read": change != "test_once"}),
        )
        if change == "expiry":
            async with svc.repo.transaction():
                await s.execute(
                    text(
                        "UPDATE workbench_calls SET read_scope_until=now() WHERE id=:id"
                    ),
                    {"id": first["id"]},
                )
        if change == "connection":
            await confirm(svc, OWNER, asset["id"], "pause", 1)
            with pytest.raises(CapabilityError):
                await request_call(svc, sid, token, key, args, call_id="after-change")
            return
        if change == "selection":
            sel = await svc.choices.selection(OWNER, sid)
            await svc.choices.save_selection(
                OWNER,
                sid,
                SelectionPut(
                    revision=sel["revision"],
                    tool_proofs=selected_proofs(sel, key),
                    purpose="Another purpose",
                ),
            )
            run = await svc.turns.prepare(OWNER, sid)
            token = run["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
                "Authorization"
            ].split()[1]
        if change == "wrong_result":
            remote.wrong_result = True
            result = await request_call(
                svc, sid, token, key, args, call_id="bad-provider"
            )
            assert (
                result["status"] == "failed"
                and "untagged" not in str(result)
                and "unapproved" not in str(result)
            )
            return
        await prompt(svc, sid, token, key, args, "next")
        assert len(remote.calls) == 1


@pytest.mark.parametrize("sent", [False, True])
async def test_revocation_during_read_blocks_dispatch_or_withholds_result(db, sent):
    remote = Records()
    sid, _, key, token = await setup(db, remote, READ)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        args = {"id": "a"}
        first = await prompt(svc, sid, token, key, args, "first")
        await svc.actions.decide(
            OWNER,
            first["id"],
            approval(first).model_copy(update={"remember_read": True}),
        )

        async def revoke():
            async with db() as other:
                await stop_read(
                    service(
                        WorkbenchRepository(other), remote, operations=(READ_POLICY,)
                    ),
                    OWNER,
                    first["id"],
                )

        if sent:
            remote.after_dispatch = revoke
        else:
            remote.before_dispatch = revoke
        result = await request_call(
            svc, sid, token, key, args, call_id="revoked-during-read"
        )
        assert result["result"] is None
        assert result["status"] == ("authorization_changed" if sent else "failed")
        stored = await svc.repo.capability_call(OWNER, result["call_id"])
        assert stored["status"] == ("succeeded" if sent else "failed")
        assert len(remote.calls) == 1 + int(sent)


async def test_write_approval_is_once_only_and_binds_recipient_body_and_bytes(db):
    remote = Records()
    sid, asset, key, token = await setup(db, remote, SEND)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(SEND_POLICY,))
        args = {
            "to": "buyer",
            "body": "draft",
            "attachments": [
                {"name": "report", "content_base64": base64.b64encode(b"v1").decode()}
            ],
        }
        first = await prompt(svc, sid, token, key, args, "write-1")
        view = (await svc.actions.calls(OWNER, sid))[0]
        assert view["detail"]["approval"]["attachments"] == [
            {"name": "report", "size": 2, "sha256": hashlib.sha256(b"v1").hexdigest()}
        ]
        with pytest.raises(CapabilityError):
            await svc.actions.decide(
                OWNER,
                first["id"],
                approval(first).model_copy(update={"remember_read": True}),
            )
        for index, modified in enumerate(
            [
                args | {"to": "another"},
                args | {"body": "final"},
                args | {"attachments": [{"name": "report", "content_base64": "djI="}]},
            ]
        ):
            changed = await prompt(svc, sid, token, key, modified, f"change-{index}")
            with pytest.raises(Forbidden):
                await svc.actions.decide(OWNER, changed["id"], approval(first))
        with pytest.raises(CapabilityError):
            await request_call(
                svc,
                sid,
                token,
                key,
                args
                | {
                    "attachments": [
                        {"name": "report", "url": "https://example.test/latest"}
                    ]
                },
                call_id="mutable",
            )
        assert not remote.calls

        async def accept():
            async with db() as other:
                return await service(
                    WorkbenchRepository(other), remote, operations=(SEND_POLICY,)
                ).actions.decide(OWNER, first["id"], approval(first))

        await asyncio.gather(accept(), accept())
        assert remote.calls == [("send", args)]
        pending = await prompt(svc, sid, token, key, args, "another-action")
        await confirm(svc, OWNER, asset["id"], "pause", 1)
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, pending["id"], approval(pending))
        assert len(remote.calls) == 1


async def test_method_awaits_owner_once_and_reuses_only_its_live_step_grant(db):
    from method_access_support import ACCESS
    from test_method_capabilities_db import setup_method

    from app.application.workbench.expert_desk import ExpertDesk

    access = deepcopy(ACCESS)
    access.update(
        operations=["read"],
        resources=[
            {"resource_kind": "connector", "resource_role": "record", "values": ["a"]}
        ],
    )
    access["data_transfer"].update(
        argument_fields=["id"], purpose="Read the selected record"
    )
    remote = Records()
    sid, task, _, _, _, _, key, token, _ = await setup_method(
        db, access=access, remote=remote, operation=READ_POLICY
    )
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        args = {"id": "a"}
        first = await prompt(svc, sid, token, key, args, "task-read")
        assert (
            first["task_id"] == task
            and (await svc.repo.get_task(task))["state"] == "WAITING"
        )
        review = await ExpertDesk(svc.repo).review(
            first["interaction_id"], owner_actor_id=OWNER
        )
        assert review["subject"]["connector_call_id"] == first["id"]
        assert [o["id"] for o in review["pending"]["options"]] == [
            "accept",
            "accept_read_scope",
            "decline",
        ]
        await svc.actions.decide(
            OWNER,
            first["id"],
            approval(first).model_copy(update={"remember_read": True}),
        )
        assert (await svc.repo.get_task(task))["state"] == "RUNNING"
        again = await request_call(
            svc, sid, token, key, args, call_id="another-task-read"
        )
        raw = await svc.repo.capability_call(OWNER, again["call_id"])
        assert (
            again["status"] == "succeeded"
            and raw["task_id"] == task
            and raw["interaction_id"] is None
        )
        assert raw["parent_call_id"] == first["parent_call_id"]
        with pytest.raises(CapabilityError):
            await request_call(svc, sid, token, key, {"id": "b"}, call_id="outside")
        view = await svc.choices.selection(OWNER, sid)
        await decide_current(
            svc,
            OWNER,
            view,
            "withdraw",
        )
        with pytest.raises((CapabilityError, Forbidden)):
            await request_call(svc, sid, token, key, args, call_id="revoked-method")
        assert len(remote.calls) == 2


async def test_oauth_account_switch_cannot_inherit_another_accounts_read_approval(
    db, monkeypatch
):
    from test_connection_oauth_db import Provider

    from app.domain.workbench.tool_operations import OperationCatalog

    p = Provider(db, monkeypatch)
    _, _, sid = await seed(db)
    p.remote = Records()
    p.providers[1] = p.providers[1].model_copy(
        update={"tool_scopes": {READ["name"]: ("use",)}}
    )
    policy = READ_POLICY
    args = {"id": "external-task"}
    async with db() as s:
        svc = p.service(s)
        svc.operations = OperationCatalog((policy,))
        for index in (1, 2):
            p.account = f"external-{index}"
            asset = await p.connect()
            key = tool_key(asset["id"], policy.tool_name)
            current = await svc.choices.selection(OWNER, sid)
            await svc.choices.save_selection(
                OWNER,
                sid,
                SelectionPut(
                    revision=current["revision"],
                    tool_proofs=selected_proofs(current, key),
                    purpose="Read one task",
                ),
            )
            run = await svc.turns.prepare(OWNER, sid)
            token = run["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
                "Authorization"
            ].split()[1]
            call = await prompt(svc, sid, token, key, args, f"account-{index}")
            if index == 1:
                approved = approval(call)
                await svc.actions.decide(
                    OWNER,
                    call["id"],
                    approved.model_copy(update={"remember_read": True}),
                )
                repeat = await request_call(
                    svc, sid, token, key, args, call_id="same-account"
                )
                assert repeat["result"]["structuredContent"] == {
                    "id": "external-task",
                    "value": 10,
                }
            else:
                with pytest.raises(Forbidden):
                    await svc.actions.decide(OWNER, call["id"], approved)
        assert p.remote.calls == [(READ["name"], args)] * 2


async def test_set_scope_covers_subsets_without_combining_approvals_and_filters_outputs(
    db,
):
    tool = deepcopy(READ)
    tool["inputSchema"] = {
        "type": "object",
        "properties": {
            "filter": {
                "type": "object",
                "properties": {
                    "ids": {"type": "array", "items": {"type": "string"}},
                    "period": {"type": "string"},
                },
                "required": ["ids", "period"],
                "additionalProperties": False,
            }
        },
        "required": ["filter"],
    }
    reviewed = policy(
        tool,
        operation="read",
        effect="read",
        resources=[
            ResourceBinding(
                resource_role="record",
                argument_path=("filter", "ids"),
                cardinality="many",
            )
        ],
        read_result_id_field="id",
        read_result_items_field="records",
        read_result_fields=["value"],
    )

    class Batch(Records):
        async def call(self, url, token, name, arguments):
            self.calls.append(arguments)
            ids = list(arguments["filter"]["ids"])
            if self.wrong_result:
                ids[-1] = "external-record"
            return {
                "structuredContent": {
                    "records": [{"id": i, "value": 3, "extra": "hidden"} for i in ids],
                    "extra": "hidden",
                },
                "content": [{"type": "text", "text": "hidden"}],
            }

    remote = Batch()
    remote.tools = [tool]
    sid, _, key, token = await setup(db, remote, tool, policies=(reviewed,))

    def args(ids, period="2026"):
        return {"filter": {"ids": ids, "period": period}}

    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(reviewed,))
        for ids, identifier in [(["a", "b"], "first"), (["c"], "second")]:
            initial = await prompt(svc, sid, token, key, args(ids), identifier)
            await svc.actions.decide(
                OWNER,
                initial["id"],
                approval(initial).model_copy(update={"remember_read": True}),
            )
        sub = await request_call(svc, sid, token, key, args(["b"]), call_id="subset")
        assert sub["result"]["structuredContent"] == {
            "records": [{"id": "b", "value": 3}]
        } and "hidden" not in str(sub)
        await prompt(svc, sid, token, key, args(["b", "c"]), "two-grants")
        await prompt(svc, sid, token, key, args(["a"], "2025"), "new-filter")
        remote.wrong_result = True
        bad = await request_call(
            svc, sid, token, key, args(["a", "b"]), call_id="bad-result"
        )
        assert (
            bad["status"] == "failed"
            and "hidden" not in str(bad)
            and "external-record" not in str(bad)
        )
        await stop_read(svc, OWNER, initial["id"])
        await prompt(svc, sid, token, key, args(["c"]), "revoked-subset")
        remote.wrong_result = False
        assert (
            await request_call(svc, sid, token, key, args(["a"]), call_id="other-grant")
        )["status"] == "succeeded"


@pytest.mark.parametrize("surface", ["card", "interaction", "race"])
async def test_http_approval_and_revoke_use_authenticated_owner_receipt(
    db, monkeypatch, surface
):
    import httpx
    from test_capability_routes_db import application

    from app.bootstrap import workbench
    from app.interfaces.endpoints import capability_routes, workbench_routes

    remote = Records()
    sid, _, key, token = await setup(db, remote, READ)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        pending = await prompt(svc, sid, token, key, {"id": "a"}, "api-call")
    app = application(db, remote)

    async def scoped_service():
        async with db() as s:
            yield service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))

    async def db_session():
        async with db() as s:
            yield s

    monkeypatch.setattr(
        workbench,
        "capability_service",
        lambda repo: service(repo, remote, operations=(READ_POLICY,)),
    )
    app.dependency_overrides[workbench_routes.get_db_session] = db_session
    app.dependency_overrides[workbench_routes.require_workbench_enabled] = lambda: None
    app.dependency_overrides[capability_routes.service] = scoped_service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as http:
        path = "/api/workbench/capability-calls/" + pending["id"]
        body = approval(pending).model_dump() | {"remember_read": True}
        if surface == "race":
            from uuid import uuid4

            first, second = str(uuid4()), str(uuid4())
            alternate = (
                "/api/workbench/interactions/" + pending["interaction_id"] + "/respond"
            )
            action = body | {
                "interaction_id": pending["interaction_id"],
                "answer_id": first,
            }
            denial = {
                "answer_id": second,
                "token": body["token"],
                "subject_digest": body["subject_digest"],
                "decision": "decline",
            }
            one, two = await asyncio.gather(
                http.post(path + "/decision", json=action),
                http.post(alternate, json=denial),
            )
            assert one.status_code == two.status_code == 200, (one.text, two.text)
            recorded = one.json()["business_decision"]
            assert recorded == two.json()["business_decision"]
            assert recorded["options"] == [] and recorded["status"] == "consumed"
            allowed = recorded["choice"] == "accept_read_scope"
            assert recorded["answer_id"] == (first if allowed else second)
            assert len(remote.calls) == int(allowed)
            collision = await http.post(
                alternate,
                json=denial
                | {
                    "answer_id": recorded["answer_id"],
                    "decision": "decline" if allowed else "accept",
                },
            )
            assert collision.status_code == 409
            repeated = await http.post(path + "/decision", json=action)
            assert (
                repeated.status_code == 200
                and repeated.json()["business_decision"] == recorded
            )
            assert len(remote.calls) == int(allowed)
            return
        if surface == "card":
            receipt = await http.post(path + "/decision", json=body)
        else:
            receipt = await http.post(
                "/api/workbench/interactions/" + pending["interaction_id"] + "/respond",
                json={
                    "token": body["token"],
                    "subject_digest": body["subject_digest"],
                    "decision": "accept_read_scope",
                },
            )
        assert receipt.status_code == 200, receipt.text
        listed = await http.get(
            f"/api/workbench/sessions/{sid}/capability-calls",
            params={"call_id": pending["id"]},
        )
        assert listed.status_code == 200, listed.text
        calls = listed.json()["calls"]
        assert len(calls) == 1 and calls[0]["detail"]["approval"]["granted"]
        assert calls[0]["business_decision"] == receipt.json()["business_decision"]
        assert calls[0]["business_decision"]["choice"] == "accept_read_scope"
        async with db() as s:
            from app.application.workbench.expert_desk import ExpertDesk

            review = await ExpertDesk(WorkbenchRepository(s, browser_view=True)).review(
                pending["interaction_id"], owner_actor_id=OWNER
            )
        assert (
            not review["subject"]
            and review["decision"]["chosen"] == "accept_read_scope"
        )
        assert review["decision"]["receipt"] == {
            "kind": "business",
            "status": "succeeded",
            "call_id": pending["id"],
        }
        missing = await http.get(
            f"/api/workbench/sessions/{sid}/capability-calls", params={"call_id": sid}
        )
        assert missing.json() == {"calls": []}
        assert (await http.post(path + "/revoke-read", json={})).status_code in (
            404,
            405,
        )
        url = "/api/workbench/read-approvals/" + pending["id"]
        preview = await http.get(url)
        assert preview.status_code == 200 and preview.json()["impact"]["succeeded"] == 1
        assert (
            "read_offer_key" not in preview.text
            and "approval_token" not in preview.text
        )
        target = url + "/withdrawals"
        assert (await http.post(target, json={})).status_code == 422
        from uuid import uuid4

        cmd = {"operation_id": str(uuid4()), "revision": preview.json()["revision"]}
        assert (
            await http.post(target, json=cmd | {"revision": "0" * 64})
        ).status_code == 409
        revoked = await http.post(target, json=cmd)
        assert (
            revoked.status_code == 200
            and revoked.json()["approval_id"] == pending["id"]
        )
        assert (await http.post(target, json=cmd)).json() == revoked.json()
        assert (
            await http.get(target + "/" + cmd["operation_id"])
        ).json() == revoked.json()
        assert (await http.get(url)).json()["state"] == "withdrawn"
        assert (
            await http.post(target, json=cmd | {"operation_id": str(uuid4())})
        ).status_code == 409
        assert (await http.get(target + "/" + str(uuid4()))).status_code == 404
        assert len(remote.calls) == 1


@pytest.mark.parametrize("reason", ["unreviewed", "missing-purpose"])
async def test_read_hint_or_empty_purpose_cannot_create_scope(db, reason):
    remote = Records()
    reviewed = (
        READ_POLICY
        if reason == "missing-purpose"
        else policy(
            READ, operation="read", effect="read", resources=READ_POLICY.resources
        )
    )
    sid, _, key, token = await setup(
        db,
        remote,
        READ,
        policies=(reviewed,),
        purpose="" if reason == "missing-purpose" else "Review",
    )
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(reviewed,))
        first = await prompt(svc, sid, token, key, {"id": "a"}, "no-scope")
        assert not first["detail"].get("read_offer_key")
        with pytest.raises(CapabilityError):
            await svc.actions.decide(
                OWNER,
                first["id"],
                approval(first).model_copy(update={"remember_read": True}),
            )
        assert not remote.calls


@pytest.mark.parametrize("bad", ["subject_digest", "token", "identity", "category"])
async def test_completed_action_rechecks_the_original_decision_before_replay(db, bad):
    from uuid import uuid4

    from app.domain.workbench.errors import WorkbenchError

    remote = Records()
    sid, _, key, token = await setup(db, remote, READ)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        first = await prompt(svc, sid, token, key, {"id": "a"}, "original")
        answer = approval(first)
        done = await svc.actions.decide(OWNER, first["id"], answer)
        assert done["status"] == "succeeded"
        if bad == "category":
            async with svc.repo.transaction():
                await s.execute(
                    text("""UPDATE workbench_interactions
                  SET prompt=jsonb_set(prompt,'{subject,approval_kind}','"codex"'::jsonb)
                  WHERE id=:id"""),
                    {"id": first["interaction_id"]},
                )
        else:
            change = {
                "subject_digest": {"subject_digest": "0" * 64},
                "token": {"token": "x" * 32},
                "identity": {"interaction_id": uuid4()},
            }[bad]
            answer = answer.model_copy(update=change)
        with pytest.raises(WorkbenchError):
            await svc.actions.decide(OWNER, first["id"], answer)
        assert len(remote.calls) == 1


async def test_changed_read_offer_cannot_create_a_remembered_permission(db):
    from app.domain.workbench.errors import WorkbenchError

    remote = Records()
    sid, _, key, token = await setup(db, remote, READ)
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        first = await prompt(svc, sid, token, key, {"id": "a"}, "scope")
        async with svc.repo.transaction():
            await s.execute(
                text("""UPDATE workbench_interactions
                SET prompt=jsonb_set(prompt,'{options}',(prompt->'options')-1)
                WHERE id=:id"""),
                {"id": first["interaction_id"]},
            )
        with pytest.raises(WorkbenchError):
            await svc.actions.decide(
                OWNER,
                first["id"],
                approval(first).model_copy(update={"remember_read": True}),
            )
        assert not remote.calls
        assert not (await svc.repo.capability_call(OWNER, first["id"]))[
            "read_scope_key"
        ]


@pytest.mark.parametrize(
    "change",
    ["unchanged", "disabled", "content", "expired", "turn", "decision", "credential"],
)
async def test_approved_unsent_survives_restart_and_rechecks_original(
    db, monkeypatch, change
):
    remote = Records()
    sid, asset, key, token = await setup(db, remote, SEND)
    args = {
        "to": "buyer",
        "body": "signed",
        "attachments": [{"name": "report", "content_base64": "djE="}],
    }

    def build(session):
        return service(WorkbenchRepository(session), remote, operations=(SEND_POLICY,))

    async with db() as s:
        svc = build(s)
        call = await prompt(svc, sid, token, key, args, "unsent")
        cid = call["id"]

        async def disconnected(*args, **kwargs):
            raise ConnectionError("lost client after decision")

        monkeypatch.setattr(svc.delivery, "dispatch_approved", disconnected)
        with pytest.raises(ConnectionError):
            await svc.actions.decide(OWNER, cid, approval(call))
    async with db() as s:
        svc = build(s)
        row = await svc.repo.capability_call(OWNER, cid)
        assert row["status"] == "pending_dispatch"
        assert row["business_decision"]["choice"] == "accept" and not remote.calls
        receipt = await svc.actions.decide(OWNER, cid, approval(call))
        assert receipt["status"] == "pending_dispatch" and not remote.calls
        async with svc.repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_calls SET updated_at=now()-interval '3 minutes' WHERE id=:id"
                ),
                {"id": cid},
            )
            if change == "content":
                await s.execute(
                    text(
                        "UPDATE workbench_calls SET detail=jsonb_set(detail,'{arguments,to}',to_jsonb('other'::text)) WHERE id=:id"
                    ),
                    {"id": cid},
                )
            elif change == "disabled":
                await s.execute(
                    text(
                        "UPDATE workbench_capability_assets SET status='disabled' WHERE id=:id"
                    ),
                    {"id": asset["id"]},
                )
            elif change == "turn":
                await s.execute(
                    text(
                        "UPDATE workbench_capability_selections SET runtime=jsonb_set(runtime,'{aborted}','true') WHERE session_id=:sid"
                    ),
                    {"sid": sid},
                )
            elif change == "expired":
                await s.execute(
                    text(
                        "UPDATE workbench_interactions SET expires_at=now()-interval '1 minute' WHERE id=:id"
                    ),
                    {"id": call["interaction_id"]},
                )
            elif change == "decision":
                await s.execute(
                    text(
                        "UPDATE workbench_interactions SET subject_digest=repeat('0',64) WHERE id=:id"
                    ),
                    {"id": call["interaction_id"]},
                )
        await svc.repo.recover_calls(OWNER, sid)
        assert (await svc.repo.capability_call(OWNER, cid))[
            "status"
        ] == "pending_dispatch"

    from app.application.workbench.runner import Runner
    from app.bootstrap.workbench import workbench_stores
    from app.infrastructure.workbench.app_server_client import WsAppServerConnector
    from app.infrastructure.workbench.publisher import RedisPublisher

    def worker(repo):
        svc = service(repo, remote, operations=(SEND_POLICY,))
        if change == "credential":
            from cryptography.fernet import Fernet

            svc.cipher = Fernet(Fernet.generate_key())
        return svc

    async def recover(name):
        runner = Runner(
            workbench_stores(db),
            connector=WsAppServerConnector(),
            publisher=RedisPublisher(None, "test"),
            runner_id=name,
            capabilities=worker,
        )
        await runner._approved_actions()
        await runner.approval_recovery.drain()

    await asyncio.gather(recover("a"), recover("b"))
    await recover("restarted")
    async with db() as s:
        current = await build(s).repo.capability_call(OWNER, cid)
        if change == "unchanged":
            assert current["status"] == "succeeded" and remote.calls == [("send", args)]
        else:
            assert current["status"] == "not_dispatched" and not remote.calls
        if change != "decision":
            assert (
                current["business_decision"] == row["business_decision"]
                or change == "expired"
            )


async def test_lost_after_external_send_does_not_reenter_dispatch_queue(
    db, monkeypatch
):
    remote = Records()
    sid, _, key, token = await setup(db, remote, SEND)
    args = {
        "to": "buyer",
        "body": "signed",
        "attachments": [{"name": "report", "content_base64": "djE="}],
    }
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(SEND_POLICY,))
        call = await prompt(svc, sid, token, key, args, "lost-receipt")
        update = svc.repo.update_call

        async def lose_reply(owner, cid, status, detail):
            if status == "succeeded":
                raise ConnectionError("lost after actual delivery")
            await update(owner, cid, status, detail)

        monkeypatch.setattr(svc.repo, "update_call", lose_reply)
        with pytest.raises(ConnectionError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert remote.calls == [("send", args)]
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(SEND_POLICY,))
        async with svc.repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_calls SET updated_at=now()-interval '3 minutes' WHERE id=:id"
                ),
                {"id": call["id"]},
            )
        await recover_approved(
            db, lambda repo: service(repo, remote, operations=(SEND_POLICY,))
        )
        await svc.repo.recover_calls(OWNER, sid)
        assert (await svc.actions.decide(OWNER, call["id"], approval(call)))[
            "status"
        ] == "unknown"
        assert remote.calls == [("send", args)]


@pytest.mark.parametrize(
    "bad", ["missing_kind", "mixed_request", "native_option", "conflicting_option"]
)
async def test_an_unbound_business_prompt_cannot_issue_a_decision(db, bad):
    from app.domain.workbench.errors import WorkbenchError
    from app.domain.workbench.native_approval import visible_prompt

    remote = Records()
    sid, _, key, token = await setup(db, remote, READ)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote, operations=(READ_POLICY,))
        call = await prompt(svc, sid, token, key, {"id": "a"}, "scope")
        update = {
            "missing_kind": "prompt #- '{subject,approval_kind}'",
            "mixed_request": "jsonb_set(prompt,'{subject,request_id}',to_jsonb('channel'::text))",
            "native_option": """jsonb_set(prompt,'{options}','[{"id":"accept","label":"once"}]'::jsonb)""",
            "conflicting_option": """jsonb_set(prompt,'{options}','[{"id":"decline","value":"accept","label":"once"}]'::jsonb)""",
        }[bad]
        async with repo.transaction():
            await session.execute(
                text(f"update workbench_interactions set prompt={update} where id=:id"),
                {"id": call["interaction_id"]},
            )
        pending = await repo.get_interaction(call["interaction_id"])
        assert not visible_prompt(pending)["options"]
        original = await repo.capability_call(OWNER, call["id"])
        if bad in ("missing_kind", "mixed_request"):
            assert "business_decision" not in original
        else:
            assert original["business_decision"]["options"] == []
        with pytest.raises(WorkbenchError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert (await repo.get_interaction(call["interaction_id"]))[
            "status"
        ] == "pending"
        assert not remote.calls


async def test_independent_same_scope_grants_cannot_revoke_each_other(db):
    remote = Records()
    sid, _, key, token = await setup(db, remote, READ)
    args = {"id": "report", "view": "summary"}
    async with db() as s:
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        a, b = [
            await prompt(svc, sid, token, key, args, n) for n in ("previous", "next")
        ]
        for call in (a, b):
            await svc.actions.decide(
                OWNER,
                call["id"],
                approval(call).model_copy(update={"remember_read": True}),
            )
        before = await read_approval(svc.repo, OWNER, a["id"])
        assert before.impact is not None
        assert before.impact.independent == 1 and before.impact.succeeded == 1
        cmd = ReadWithdrawal(operation_id=uuid4(), revision=before.revision)
        with pytest.raises(StaleStateVersion):
            await withdraw_read(svc, OWNER, b["id"], cmd)
        receipt = await withdraw_read(svc, OWNER, a["id"], cmd)
        assert receipt == await read_withdrawal(
            svc.repo, OWNER, a["id"], cmd.operation_id
        )
        with pytest.raises(NotFound):
            await read_withdrawal(svc.repo, OTHER, a["id"], cmd.operation_id)
        with pytest.raises(IdempotencyConflict):
            await withdraw_read(
                svc,
                OWNER,
                b["id"],
                cmd.model_copy(
                    update={
                        "revision": (
                            await read_approval(svc.repo, OWNER, b["id"])
                        ).revision
                    }
                ),
            )
        other = await svc.repo.capability_call(OWNER, b["id"])
        assert other["read_scope_key"] and not other["read_revoked_at"]
        last = await request_call(svc, sid, token, key, args, call_id="another")
        assert last["status"] == "succeeded" and len(remote.calls) == 3
        assert (await svc.repo.capability_call(OWNER, last["call_id"]))["detail"][
            "read_approval_id"
        ] == b["id"]


async def test_concurrent_withdrawal_survives_missing_impact_and_preserves_ledger(
    db, monkeypatch
):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError
    from test_calls_db import migration

    module = migration("20261216_0099_read_withdrawals.py")

    def apply(sync, operation):
        with Operations.context(MigrationContext.configure(sync)):
            operation()

    remote = Records()
    sid, _, key, token = await setup(db, remote, READ)
    args = {"id": "report", "view": "summary"}
    async with db() as s:
        conn = await s.connection()
        await conn.run_sync(apply, module.downgrade)
        await conn.run_sync(apply, module.upgrade)
        await s.commit()
        svc = service(WorkbenchRepository(s), remote, operations=(READ_POLICY,))
        a = await prompt(svc, sid, token, key, args, "first")
        await svc.actions.decide(
            OWNER, a["id"], approval(a).model_copy(update={"remember_read": True})
        )

        async def missing(*_):
            return None

        monkeypatch.setattr(svc.repo, "read_approval_impact", missing)
        before = await read_approval(svc.repo, OWNER, a["id"])
        assert before.impact is None
        cmd = ReadWithdrawal(operation_id=uuid4(), revision=before.revision)

    async def stop():
        async with db() as s:
            return await withdraw_read(
                service(WorkbenchRepository(s), remote, operations=(READ_POLICY,)),
                OWNER,
                a["id"],
                cmd,
            )

    first, second = await asyncio.gather(stop(), stop())
    assert first == second and len(remote.calls) == 1
    async with db() as s:
        with pytest.raises(DBAPIError, match="Keep read withdrawal receipts"):
            await (await s.connection()).run_sync(apply, module.downgrade)
        await s.rollback()
        assert first == await read_withdrawal(
            WorkbenchRepository(s), OWNER, a["id"], cmd.operation_id
        )
