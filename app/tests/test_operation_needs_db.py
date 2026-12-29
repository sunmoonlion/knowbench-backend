"""Exercise the conversation gateway, user decision and original turn binding together."""

import asyncio
import json
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from selection_fixture import selected_proofs
from sqlalchemy import text
from test_capabilities_db import Remote, body, service
from test_capability_routes_db import application
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from turn_model_fixture import platform_turn

from app.application.workbench import operation_needs as flow
from app.application.workbench.session_service import SessionService
from app.domain.workbench.operation_needs import HELPER
from app.infrastructure.workbench.repository import WorkbenchRepository


async def original(
    db,
    *,
    kind="chat",
    question="Notify someone",
    accounts=("Office",),
    enabled=None,
    temporary=False,
):
    _, sb, sid = await seed(db, kind=kind)
    remote = Remote()
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        for label in accounts:
            asset = await svc.library.create_connection(
                OWNER,
                body(label).model_copy(
                    update={"name": label, "account_label": label + "@test"}
                ),
            )
            if label == enabled:
                from app.domain.workbench.capabilities import SelectionPut, tool_key

                current = await svc.choices.selection(OWNER, sid)
                await svc.choices.save_selection(
                    OWNER,
                    sid,
                    SelectionPut(
                        revision=current["revision"],
                        tool_proofs=selected_proofs(
                            current, tool_key(asset["id"], "send")
                        ),
                        purpose="Office only",
                    ),
                )
        async with repo.transaction():
            await repo.set_session_thread(sid, "thread")
        from app.domain.workbench.message_resources import MessageResources

        picked = await repo.capability_selection(OWNER, sid)
        resources = MessageResources(
            mode="only" if temporary else "session",
            revision=picked["revision"],
            refs=tuple(picked["detail"]["tools"]) if temporary else (),
        )
        _, accepted = await platform_turn(
            SessionService(repo), sid, OWNER, question, "question", resources=resources
        )
        selected = await repo.capability_selection(OWNER, sid)
        prepared = await svc.turns.prepare(OWNER, sid, binding=resources.bind(selected))
        cfg = prepared["config"]["mcp_servers.sunmoon_capabilities"]
        assert HELPER in cfg["enabled_tools"]
        async with repo.transaction():
            await s.execute(
                text("""UPDATE workbench_commands SET status='done',dispatch_state='confirmed',
                capability_scope=:scope WHERE id=:id"""),
                dict(scope=prepared["scope_id"], id=accepted["command_id"]),
            )
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={
                    "request_id": "question",
                    "by": "user",
                    "command_id": accepted["command_id"],
                    "thread_id": "thread",
                    "turn": {"id": "turn"},
                },
            )
            await repo.capability_runtime_event(
                sid, prepared["scope_id"], "turn", started=True
            )
    return sid, sb, remote, cfg["http_headers"]


async def ask(db, http, sid, headers, *, args=None, call="call", observe=True):
    args = args or dict(operation="send", reason="Notify one customer")
    if observe:
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await repo.append_event(
                    session_id=sid,
                    kind="item",
                    event_type="item/started",
                    payload={
                        "threadId": "thread",
                        "turnId": "turn",
                        "item": dict(
                            id=call,
                            type="mcpToolCall",
                            server="sunmoon_capabilities",
                            tool=HELPER,
                            arguments=args,
                        ),
                    },
                )
    metadata = {
        "callId": call,
        "threadId": "thread",
        "x-codex-turn-metadata": {"thread_id": "thread", "turn_id": "turn"},
    }
    result = await http.post(
        "/api/mcp/capabilities/" + sid,
        headers=headers,
        json=dict(
            id=1,
            method="tools/call",
            params=dict(name=HELPER, arguments=args, _meta=metadata),
        ),
    )
    if not observe:
        assert result.status_code == 403 or "error" in result.json()
        return
    assert result.status_code == 200 and "result" in result.json(), result.text
    return json.loads(result.json()["result"]["content"][0]["text"])


async def finish(db, sid):
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/completed",
                payload={
                    "threadId": "thread",
                    "turn": {"id": "turn", "status": "completed"},
                },
            )
            await repo.capability_runtime_event(sid, None, "turn", started=False)


def client(db, remote):
    return AsyncClient(
        transport=ASGITransport(app=application(db, remote)),
        base_url="https://testserver",
    )


def path(sid):
    return "/api/workbench/sessions/" + sid + "/operation-needs"


async def card(http, sid):
    result = await http.get(path(sid))
    assert result.status_code == 200, result.text
    [item] = result.json()["items"]
    return item


def select(item):
    return dict(
        decision_id=str(uuid4()),
        revision=item["revision"],
        action="enable",
        proof=item["options"][0]["proof"],
        platform_budget=item["platform_budget"],
    )


@pytest.mark.parametrize("kind", ["chat", "work"])
async def test_owner_continues_once_after_original_turn(db, kind):
    sid, sb, remote, headers = await original(db, kind=kind)
    async with client(db, remote) as http:
        assert await ask(db, http, sid, headers) == {"status": "recorded"}
        assert await ask(db, http, sid, headers, call="second") == {
            "status": "recorded"
        }
        item = await card(http, sid)
        assert item["status"] == "open" and len(item["options"]) == 1, item
        url = path(sid) + "/" + item["id"]
        pick = select(item)
        res = await http.post(url, json=pick)
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "waiting", res.text
        assert (await http.post(url, json=pick)).json() == res.json()
        assert (await http.post(url, json=select(item))).status_code == 409
        async with db() as s:
            repo = WorkbenchRepository(s)
            assert not await repo.waiting_needs({sb})
            selected = await repo.capability_runtime_by_session(sid)
            assert selected is not None
            assert (
                not selected["runtime"]["tools"]
                and len(selected["detail"]["tools"]) == 1
            )
        await finish(db, sid)
        async with db() as s:
            [due] = await WorkbenchRepository(s).waiting_needs({sb})

        async def dispatch():
            async with db() as s:
                await flow.schedule(service(WorkbenchRepository(s), remote), due)

        await asyncio.gather(dispatch(), dispatch())
        status = await card(http, sid)
        assert status["status"] == "queued", status
        assert (await http.post(url, json=pick)).json() == status
        async with db() as s:
            repo = WorkbenchRepository(s)
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_turn_requests"))
                == 2
            )
            question = await repo.need_question(OWNER, sid)
            assert (
                question.request_id == status["continuation_id"]
                and question.parent == item["id"]
            )
            assert "Notify someone" not in question.question
            assert not await repo.waiting_needs({sb})
        assert not remote.calls


@pytest.mark.parametrize(
    "case",
    [
        "decline",
        "stopped",
        "cancel_wait",
        "replace",
        "changed",
        "revoke",
        "ambiguous",
        "named",
        "forged",
        "unconnected",
    ],
)
async def test_operation_confirmation_never_substitutes_another_account(db, case):
    sid, sb, remote, headers = await original(
        db,
        accounts=() if case == "unconnected" else ("West", "East"),
        question="Notify from West" if case == "named" else "Notify someone",
    )
    async with client(db, remote) as http:
        if case == "forged":
            await ask(db, http, sid, headers, observe=False)
            assert not (await http.get(path(sid))).json()["items"]
            return
        assert await ask(db, http, sid, headers) == {"status": "recorded"}
        item = await card(http, sid)
        url = path(sid) + "/" + item["id"]
        if case == "unconnected":
            assert not item["options"] and item["reason"] == "account"
            return
        assert len(item["options"]) == (1 if case == "named" else 2)
        pick = select(item)
        if case == "ambiguous":
            del pick["proof"]
            assert (await http.post(url, json=pick)).status_code == 422
            assert (await card(http, sid))["status"] == "open"
            return
        if case == "decline":
            res = await http.post(
                url,
                json=dict(
                    action="decline",
                    decision_id=str(uuid4()),
                    revision=item["revision"],
                ),
            )
            assert res.status_code == 200 and res.json()["status"] == "declined"
            await ask(db, http, sid, headers, call="later")
            assert (await card(http, sid))["status"] == "declined"
        if case == "changed":
            from app.domain.workbench.capabilities import SelectionPut

            async with db() as s:
                svc = service(WorkbenchRepository(s), remote)
                await svc.choices.save_selection(
                    OWNER,
                    sid,
                    SelectionPut(
                        revision=item["revision"],
                        purpose="other tab",
                        tool_proofs=selected_proofs(
                            await svc.choices.selection(OWNER, sid),
                            item["options"][1]["key"],
                        ),
                    ),
                )
            assert (await http.post(url, json=pick)).status_code == 409
            pick = select(await card(http, sid))
        if case not in ("decline", "named"):
            res = await http.post(url, json=pick)
            assert res.status_code == 200, res.text
        async with db() as s:
            repo = WorkbenchRepository(s)
            if case in ("named", "revoke"):
                async with repo.transaction():
                    aid = item["options"][0]["connection_id"]
                    a = await repo.capability_asset(OWNER, aid, lock=True)
                    await repo.capability_update(
                        OWNER, aid, a["revision"], status="disabled", detail=a["detail"]
                    )
            if case == "stopped":
                async with repo.transaction():
                    await repo.record_turn_stop(OWNER, "question", str(uuid4()), "turn")
        if case == "cancel_wait":
            cancel = url + "/stop"
            assert (
                await http.post(cancel, json={"decision_id": str(uuid4())})
            ).status_code == 409
            for _ in range(2):
                stopped = await http.post(
                    cancel, json={"decision_id": pick["decision_id"]}
                )
                assert (
                    stopped.status_code == 200
                    and stopped.json()["status"] == "cancelled"
                )
        if case == "named":
            current = await card(http, sid)
            assert not current["options"] and current["reason"] == "account"
            assert (await http.post(url, json=pick)).status_code == 409
        await finish(db, sid)
        async with db() as s:
            repo = WorkbenchRepository(s)
            if case == "replace":
                await platform_turn(
                    SessionService(repo),
                    sid,
                    OWNER,
                    "Different question",
                    "replacement",
                )
            if case in ("decline", "named", "cancel_wait"):
                assert not await repo.waiting_needs({sb})
            else:
                [due] = await repo.waiting_needs({sb})
                await flow.schedule(service(repo, remote), due)
            assert await s.scalar(
                text("SELECT count(*) FROM workbench_turn_requests")
            ) == (2 if case in ("replace", "changed") else 1)
            selected = await repo.capability_runtime_by_session(sid)
            assert selected
            assert len(selected["detail"]["tools"]) == (
                0 if case in ("decline", "named") else 2 if case == "changed" else 1
            )
            if case == "changed":
                assert selected["detail"]["purpose"] == "other tab"
        assert (await card(http, sid))["status"] == dict(
            stopped="cancelled",
            cancel_wait="cancelled",
            replace="cancelled",
            changed="queued",
            revoke="blocked",
            decline="declined",
            named="open",
        )[case]
        assert not remote.calls


@pytest.mark.parametrize(
    "case", ["delivered", "unconfirmed", "revoked", "thread_lost", "preparation_failed"]
)
async def test_runner_loads_only_the_new_operation_without_restarting_the_thread(
    db, case
):
    from test_workbench_modes_db import closing, sent
    from test_workbench_runner_db import TOKEN, FakeAppServer, turn_completed

    from app.bootstrap.workbench import build_runner
    from app.infrastructure.workbench.publisher import RedisPublisher

    class Host(FakeAppServer):
        async def handle(self, ws, msg):
            if msg["method"] == "mcpServerStatus/list":
                assert msg["params"]["threadId"] == "thread"
                tool = {"name": item["options"][0]["key"]}
                server = {"name": "sunmoon_capabilities", "tools": {"slot": tool}}
                await ws.send(
                    json.dumps({"id": msg["id"], "result": {"data": [server]}})
                )
                return
            if case == "preparation_failed" and msg["method"] == "thread/read":
                await ws.send(
                    json.dumps(
                        {
                            "id": msg["id"],
                            "error": {"code": -32600, "message": "Offline"},
                        }
                    )
                )
                return
            if case == "unconfirmed" and msg["method"] == "turn/start":
                await ws.send(json.dumps({"id": msg["id"], "result": {}}))
                return
            await super().handle(ws, msg)

    fake = Host()
    fake.strict_threads = True
    if case != "thread_lost":
        fake.disk.add("thread")
    await fake.start()
    runner = build_runner(db, publisher=RedisPublisher(None, "t"), runner_id="resume")
    try:
        sid, _, remote, headers = await original(db, accounts=("A", "B"))
        runner.capabilities = lambda repo: service(repo, remote)
        async with db.begin() as s:
            await s.execute(
                text(
                    "UPDATE workbench_sandboxes SET app_server_url=:url,token_ref=:token"
                ),
                dict(url=f"ws://127.0.0.1:{fake.port}", token=f"inline:{TOKEN}"),
            )
        async with client(db, remote) as http:
            await ask(db, http, sid, headers)
            item = await card(http, sid)
            result = await http.post(path(sid) + "/" + item["id"], json=select(item))
            assert result.status_code == 200
            await finish(db, sid)
            assert await runner.run_once() == 0
            assert (await card(http, sid))["status"] == "queued"
            if case == "revoked":
                async with db.begin() as s:
                    repo = WorkbenchRepository(s)
                    aid = item["options"][0]["connection_id"]
                    asset = await repo.capability_asset(OWNER, aid, lock=True)
                    await repo.capability_update(
                        OWNER,
                        aid,
                        asset["revision"],
                        status="disabled",
                        detail=asset["detail"],
                    )
            assert await runner.run_once() == 1
            if case == "delivered":
                assert await turn_completed(db, sid, 2)
            state = await card(http, sid)
            assert (
                state["status"]
                == dict(
                    delivered="completed",
                    unconfirmed="checking",
                    revoked="blocked",
                    thread_lost="blocked",
                    preparation_failed="blocked",
                )[case]
            ), state
            assert await runner.run_once() == 0
            assert not sent(fake, "thread/start")
            starts = sent(fake, "turn/start")
            assert len(starts) == (1 if case in ("delivered", "unconfirmed") else 0)
            assert state["call_ids"] == []
            if starts:
                assert "Do not ask for approval in chat" in str(starts[0]["input"])
                assert starts[0]["threadId"] == "thread"
                assert "Notify someone" not in str(starts)
                async with db() as s:
                    repo = WorkbenchRepository(s)
                    view = await repo.capability_runtime_by_session(sid)
                    assert view and list(view["runtime"]["tools"]) == [
                        item["options"][0]["key"]
                    ]
                    if case == "delivered":
                        assert view["runtime"]["mounted"] == {
                            "thread_id": "thread",
                            "names": [item["options"][0]["key"]],
                        }
                    assert view["runtime"]["purpose"] == "Notify one customer"
                    assert list(view["runtime"]["helper_digests"]) == ["action_result"]
                    assert [
                        e["payload"]["text"]
                        for e in await repo.list_events(
                            session_id=sid, latest_user_prompt=True
                        )
                    ] == ["Notify someone"]
            assert not remote.calls
    finally:
        await closing(runner)
        await fake.close()


@pytest.mark.parametrize(
    "question,requested,allowed",
    [
        ("用项目组二发", None, ["long"]),
        ("用项目组二发", "项目组", []),
        ("Use West2.", None, ["second"]),
        ("Use West2.", "West", []),
        ("Use West@test.", "West", ["first"]),
        ("Use West@test. Also check West2.", None, ["first", "second"]),
        ("Use West@other.test.", "West", []),
    ],
)
def test_no_shorter_account_substitution(question, requested, allowed):
    from app.domain.workbench.operation_needs import MissingOperation, named_targets

    assets = [
        dict(
            kind="connection",
            id=uid,
            name=name,
            detail=dict(account_label=name + "@test"),
        )
        for uid, name in (
            ("short", "项目组"),
            ("long", "项目组二"),
            ("first", "West"),
            ("second", "West2"),
        )
    ]
    request = MissingOperation(operation="send", reason="Notify", account=requested)
    assert named_targets(assets, request, question) == allowed


async def test_selected_operation_can_be_used_and_pending_original_holds_continuation(
    db,
):
    from app.domain.workbench.capabilities import tool_key

    sid, sb, remote, headers = await original(
        db,
        question="Notify from West and East",
        accounts=("West", "East"),
        enabled="West",
    )
    async with client(db, remote) as http:
        args = dict(operation="send", reason="Notify", account="West")
        assert await ask(db, http, sid, headers, args=args) == {
            "status": "already_available"
        }
        assert not (await http.get(path(sid))).json()["items"]
        async with db() as s:
            repo = WorkbenchRepository(s)
            svc = service(repo, remote)
            west = next(
                a for a in await repo.capability_assets(OWNER) if a["name"] == "West"
            )
            key = tool_key(west["id"], "send")
            arguments = {"to": "one@example.test"}
            async with repo.transaction():
                await repo.append_event(
                    session_id=sid,
                    kind="item",
                    event_type="item/started",
                    payload={
                        "threadId": "thread",
                        "turnId": "turn",
                        "item": dict(
                            id="before",
                            type="mcpToolCall",
                            server="sunmoon_capabilities",
                            tool=key,
                            arguments=arguments,
                        ),
                    },
                )
            requested = await svc.actions.request_call(
                sid,
                headers["Authorization"].split()[1],
                key,
                arguments,
                meta={
                    "callId": "before",
                    "threadId": "thread",
                    "x-codex-turn-metadata": {"thread_id": "thread", "turn_id": "turn"},
                },
            )
            call = await repo.capability_call(OWNER, requested["call_id"])
            assert call["status"] == "awaiting_approval"
        assert await ask(
            db, http, sid, headers, args=dict(args, account="East"), call="east"
        ) == {"status": "recorded"}
        item = await card(http, sid)
        assert [option["name"] for option in item["options"]] == ["East"]
        answer = await http.post(path(sid) + "/" + item["id"], json=select(item))
        assert answer.status_code == 200, answer.text
        await finish(db, sid)
        async with db() as s:
            repo = WorkbenchRepository(s)
            [due] = await repo.waiting_needs({sb})
            await flow.schedule(service(repo, remote), due)
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_turn_requests"))
                == 1
            )
            assert await s.scalar(text("SELECT count(*) FROM workbench_calls")) == 1
        assert (await card(http, sid))["reason"] == "original_action"
        assert not remote.calls


@pytest.mark.parametrize("mode", ["plain", "tool", "changed_scope"])
async def test_history_with_request_helper_requires_unmodified_text_only_evidence(
    db, mode
):
    from test_turn_history_db import LostStart
    from test_workbench_runner_db import _started
    from turn_model_fixture import default_choice

    host = LostStart(mode)
    await host.start()
    runner = None
    remote = Remote()
    try:
        runner, _, sid, _ = await _started(db, host)
        runner.capabilities = lambda repo: service(repo, remote)
        async with db() as session:
            turns = SessionService(WorkbenchRepository(session))
            choice = await default_choice(turns, OWNER, sid)
            await turns.accept_user_turn(
                sid, OWNER, "same", "client-1", model_choice=choice
            )
        assert await runner.run_once() == 1
        async with db() as s:
            binding = await s.scalar(
                text("select native_binding from workbench_turn_claims")
            )
            assert (
                binding
                and binding["execution_tools"] == [HELPER]
                and binding["capability_scope"]
            )
        assert await runner.run_once() == 0
        assert runner.turn_lookup
        await asyncio.wait_for(host.reading.wait(), timeout=5)
        if mode == "changed_scope":
            async with db.begin() as s:
                await s.execute(
                    text(
                        "UPDATE workbench_commands SET capability_scope=:scope WHERE kind='turn.start'"
                    ),
                    dict(scope=uuid4().hex),
                )
        host.release.set()
        await asyncio.wait_for(runner.turn_lookup, timeout=5)
        async with db() as s:
            repo = WorkbenchRepository(s)
            progress = await SessionService(repo).lookup_turn(OWNER, "client-1")
            assert progress["status"] == (
                "finished" if mode == "plain" else "verification_required"
            )
            if mode == "plain":
                [accepted] = [
                    e
                    for e in await repo.list_events(session_id=sid)
                    if e["type"] == "turn/accepted"
                ]
                assert accepted["payload"]["execution_tools"] == [HELPER]
                runtime = await repo.capability_runtime_by_session(sid)
                assert runtime and runtime["runtime"]["status"] == "completed"
            assert not await repo.operation_needs(OWNER, sid)
            assert not await s.scalar(text("select count(*) from workbench_calls"))
        assert sum(r["method"] == "turn/start" for r in host.requests) == 1
        assert not remote.calls
    finally:
        host.release.set()
        if runner:
            await runner._shutdown()
        await host.close()


async def test_original_only_addition_cannot_become_a_default_or_access_both_accounts(
    db,
):
    sid, sb, remote, headers = await original(
        db,
        accounts=("First", "Second"),
        enabled="First",
        question="Notify through Second",
        temporary=True,
    )
    async with client(db, remote) as http:
        assert await ask(
            db,
            http,
            sid,
            headers,
            args=dict(operation="send", account="Second", reason="Notify"),
        ) == {"status": "recorded"}
        item = await card(http, sid)
        assert item["temporary"] and len(item["options"]) == 1
        url = path(sid) + "/" + item["id"]
        pick = select(item)
        assert (await http.post(url, json=pick)).status_code == 409
        pick["action"] = "enable_once"
        res = await http.post(url, json=pick)
        assert res.status_code == 200, res.text
        assert (await http.post(url, json=pick)).json() == res.json()
        await finish(db, sid)
        async with db() as s:
            repo = WorkbenchRepository(s)
            [due] = await repo.waiting_needs({sb})
            svc = service(repo, remote)
            await flow.schedule(svc, due)
        current = await card(http, sid)
        assert current["status"] == "queued", current
        async with db() as s:
            repo = WorkbenchRepository(s)
            svc = service(repo, remote)
            prepared = await svc.turns.prepare(OWNER, sid, continuation=item["id"])
            row = await repo.capability_selection(OWNER, sid)
            key = item["options"][0]["key"]
            assert set(row["runtime"]["tools"]) == {key}
            assert row["runtime"]["temporary_operation"] == key
            assert (
                key not in row["detail"]["tools"] and len(row["detail"]["tools"]) == 1
            )
            assert row["revision"] == item["revision"]
            await flow.require_prepared(
                svc,
                await repo.get_session(sid),
                dict(operation_need=item["id"], request_id=current["continuation_id"]),
                prepared["scope_id"],
            )
            assert not remote.calls
