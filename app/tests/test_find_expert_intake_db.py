"""找专家请求丢响应、并发重发及受理失败：真实 HTTP 与隔离 PostgreSQL。"""

import asyncio
import hashlib
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from commission_client import cancel_commission
from sqlalchemy import text
from test_formal_expert_intake_db import Registry
from test_workbench_ledger_db import db as db  # noqa: F401
from test_workbench_project_routes import machine, project
from test_workbench_routes import A, B
from test_workbench_routes import make_client as make_client  # noqa: F401

from app.application.workbench.find_expert import FindExpertService
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.web import workbench_expert

BODY = {
    "match_budget": {"limit": "2", "currency": "CNY"},
    "match_contract": "knowbench/expert-match/v5",
    "question": "核对这份文件里的条款",
    "idempotency_key": "find-retry-001",
}


@pytest_asyncio.fixture(autouse=True)
async def formal_intake(db, monkeypatch):
    registry = Registry(owner=A)
    async with db() as session:
        await session.execute(
            text(
                "INSERT INTO auth_user (id, issuer, subject, roles, scopes) "
                "VALUES (:id, 'test', :subject, '[]', '[]')"
            ),
            [{"id": actor, "subject": f"sub-{actor}"} for actor in (A, B)],
        )
        await session.commit()
    monkeypatch.setattr(
        workbench_expert,
        "find_expert_service",
        lambda session: FindExpertService(
            WorkbenchRepository(session),
            unified_entry_enabled=True,
            formal_registry=registry,
        ),
    )
    monkeypatch.setattr(workbench_expert, "publish_commands_wakeup", AsyncMock())


async def counts(db):
    async with db() as session:
        return tuple(
            [
                (
                    await session.execute(text(f"select count(*) from {table}"))
                ).scalar_one()
                for table in (
                    "workbench_sessions",
                    "workbench_tasks",
                    "workbench_commands",
                    "workbench_session_events",
                )
            ]
        )


async def test_only_explicit_valid_match_budget_can_create_work(make_client, db):
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        url = f"/api/workbench/projects/{pid}/find-expert"
        before = await counts(db)
        base = {k: v for k, v in BODY.items() if k != "match_budget"}
        for changes in (
            {},
            {"budget_limit": "2"},
            {"budget_limit": "2", "match_budget": BODY["match_budget"]},
            {"match_budget": {"currency": "USD", "limit": "2"}},
            {"match_budget": {"currency": "CNY", "limit": "0"}},
            {"match_budget": {"currency": "CNY", "limit": "100.000001"}},
            {"match_budget": {"currency": "CNY", "limit": "0.0000001"}},
        ):
            reply = await http.post(url, json=base | changes)
            assert reply.status_code == 422, reply.text
        assert await counts(db) == before


async def test_retry_returns_the_original_task_session_and_only_one_command(
    make_client, db
):
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        url = f"/api/workbench/projects/{pid}/find-expert"
        first = await http.post(url, json=BODY)
        assert first.status_code == 201, first.text
        before = await counts(db)
        replay = await http.post(url, json=BODY)
        assert replay.status_code == 201, replay.text
        assert replay.json() == first.json()
        assert await counts(db) == before
        async with db() as session:
            commands = (
                (
                    await session.execute(
                        text("select session_id, kind, payload from workbench_commands")
                    )
                )
                .mappings()
                .all()
            )
        assert len(commands) == 1
        assert commands[0]["kind"] == "task.drive"
        assert str(commands[0]["session_id"]) == first.json()["session_id"]
        assert commands[0]["payload"]["task_id"] == first.json()["task_id"]


async def test_exact_retry_of_a_pre_upgrade_request_finds_the_existing_task(
    make_client, db
):
    async with make_client(A) as http:
        pid = (await project(http, await machine(http))).json()["id"]
        url = f"/api/workbench/projects/{pid}/find-expert"
        first = await http.post(url, json=BODY)
        assert first.status_code == 201
        # Reproduce the old stored key independently of the new code.
        encoded = "\n".join((pid, BODY["question"], BODY["idempotency_key"])).encode()
        async with db() as session:
            await session.execute(
                text("update workbench_tasks set idempotency_key=:key where id=:id"),
                {
                    "key": "find-expert-" + hashlib.sha256(encoded).hexdigest()[:40],
                    "id": first.json()["task_id"],
                },
            )
            await session.commit()
        before = await counts(db)
        replay = await http.post(url, json=BODY)
        assert replay.status_code == 201 and replay.json() == first.json()
        assert (
            await http.post(
                url, json=BODY | {"match_budget": {"currency": "CNY", "limit": "4"}}
            )
        ).status_code == 409
        assert await counts(db) == before
        # Without either a current key or the sealed receipt, do not infer an
        # identity from the question and never dispatch a replacement.
        async with db() as session, session.begin():
            await session.execute(
                text("""
             UPDATE workbench_budget_members SET received_key=NULL WHERE task_id=:id
            """),
                dict(id=first.json()["task_id"]),
            )
        unknown = await http.post(url, json=BODY)
        assert unknown.status_code == 409
        assert unknown.json()["code"] == "idempotency_conflict"
        assert await counts(db) == before


async def test_changed_budget_conflicts_without_creating_an_empty_session(
    make_client, db
):
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        url = f"/api/workbench/projects/{pid}/find-expert"
        assert (await http.post(url, json=BODY)).status_code == 201
        before = await counts(db)
        changed = await http.post(
            url, json=BODY | {"match_budget": {"currency": "CNY", "limit": "3"}}
        )
        assert changed.status_code == 409
        assert changed.json()["code"] == "idempotency_conflict"
        assert await counts(db) == before


async def test_two_simultaneous_submissions_share_one_find_round(make_client, db):
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        url = f"/api/workbench/projects/{pid}/find-expert"
        one, two = await asyncio.gather(
            http.post(url, json=BODY), http.post(url, json=BODY)
        )
        assert one.status_code == two.status_code == 201, (one.text, two.text)
        assert one.json() == two.json()
        assert (await counts(db))[:3] == (1, 1, 1)


async def test_replaying_a_queued_or_cancelled_round_never_restarts_it(make_client, db):
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        url = f"/api/workbench/projects/{pid}/find-expert"
        first = await http.post(url, json=BODY)
        queued_body = BODY | {"idempotency_key": "find-deliberate-new-round"}
        queued = await http.post(url, json=queued_body)
        assert first.status_code == queued.status_code == 201
        assert first.json()["task_id"] != queued.json()["task_id"]
        before = await counts(db)
        assert before[:3] == (2, 2, 1)  # 排队者不提前派发
        assert (await http.post(url, json=queued_body)).json() == queued.json()
        assert await counts(db) == before
        tid = queued.json()["task_id"]
        assert (await cancel_commission(http, tid)).status_code == 202
        before = await counts(db)
        # 查回旧请求不要求电脑重新在线，不借重试重新建一笔付费请求。
        async with db() as session:
            await session.execute(
                text("update workbench_environments set status='offline' where id=:id"),
                {"id": env},
            )
            await session.commit()
        assert (await http.post(url, json=queued_body)).json() == queued.json()
        assert await counts(db) == before
        assert (await http.get(f"/api/workbench/find-expert/{tid}")).json()[
            "state"
        ] == "CANCELLED"


@pytest.mark.parametrize("failure", ["offline", "queue"])
async def test_failed_intake_rolls_back_session_task_events_and_command(
    make_client, db, monkeypatch, failure
):
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        url = f"/api/workbench/projects/{pid}/find-expert"
        before = await counts(db)
        if failure == "offline":
            async with db() as session:
                await session.execute(
                    text(
                        "update workbench_environments set status='offline' where id=:id"
                    ),
                    {"id": env},
                )
                await session.commit()
            response = await http.post(url, json=BODY)
            assert response.status_code == 409, response.text
            assert response.json()["code"] == "environment_offline"
        else:
            monkeypatch.setattr(
                WorkbenchRepository,
                "enqueue_command",
                AsyncMock(side_effect=RuntimeError("synthetic queue failure")),
            )
            with pytest.raises(RuntimeError, match="synthetic queue failure"):
                await http.post(url, json=BODY)
        assert await counts(db) == before


async def test_another_owner_cannot_retry_or_read_the_round(make_client, db):
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        url = f"/api/workbench/projects/{pid}/find-expert"
        first = await http.post(url, json=BODY)
        assert first.status_code == 201
    before = await counts(db)
    async with make_client(B) as http:
        await machine(http)
        refused = await http.post(url, json=BODY)
        assert refused.status_code == 404
        hidden = await http.get(f"/api/workbench/find-expert/{first.json()['task_id']}")
        assert hidden.status_code == 404
    assert await counts(db) == before


async def test_changed_question_or_project_must_not_fork_the_same_operation(
    make_client, db
):
    async with make_client(A) as http:
        env = await machine(http)
        first = (await project(http, env, "first")).json()["id"]
        other = (await project(http, env, "other")).json()["id"]
        path = f"/api/workbench/projects/{first}/find-expert"
        made = await http.post(path, json=BODY)
        assert made.status_code == 201
        before = await counts(db)
        for pid, question in [(first, "修改问题"), (other, BODY["question"])]:
            changed = await http.post(
                f"/api/workbench/projects/{pid}/find-expert",
                json=BODY | {"question": question},
            )
            assert changed.status_code == 409
        assert await counts(db) == before
        receipt = path + "/requests/" + BODY["idempotency_key"]
        result = await http.get(receipt)
        assert result.status_code == 200
        assert result.json()["task_id"] == made.json()["task_id"]
        assert result.json()["session_id"] == made.json()["session_id"]
    async with make_client(B) as other_user:
        assert (await other_user.get(receipt)).status_code == 404
    assert await counts(db) == before


async def source_question(db, owner=A):
    from app.application.workbench.session_service import SessionService

    async with db() as tx:
        repo = WorkbenchRepository(tx)
        sid = (await SessionService(repo).start(owner_actor_id=owner, kind="chat"))[
            "session_id"
        ]
        async with repo.transaction():
            for value in ["未勾选的历史内容", "源消息"]:
                event = await repo.append_event(
                    session_id=sid,
                    kind="turn",
                    event_type="turn/requested",
                    payload={"text": value, "by": "user"},
                )
    return sid, str(event["id"])


async def test_selected_materials_and_source_belong_to_one_independent_round(
    make_client, db, monkeypatch
):
    from app.interfaces.http.middleware.auth import get_web_knowbase_token_provider

    pin = {
        "material_id": "ae72a287-4a40-40f6-9947-86da01f09c2a",
        "version_no": 2,
        "sha256": "b" * 64,
    }
    available = True
    reads = []

    class Library:
        async def preparation_shelf(self, token):
            reads.append("shelf")
            return [{**pin, "name": "指定版本"}]

        async def preparation_material(self, token, mid, versions):
            assert mid == pin["material_id"] and versions == {2}
            reads.append("pin")
            return "指定版本", {(2, pin["sha256"])} if available else set()

    monkeypatch.setattr(workbench_expert, "knowbase_v2", Library)
    async with make_client(A) as http:
        make_client.app.dependency_overrides[get_web_knowbase_token_provider] = lambda: (
            AsyncMock(return_value="fixture")
        )
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        sid, event = await source_question(db)
        path = f"/api/workbench/projects/{pid}"
        url = path + "/find-expert"
        shelf = path + f"/expert-source/{sid}/materials?event_id={event}"
        original = (await http.get("/api/workbench/sessions/" + sid)).json()["session"]
        before = await counts(db)
        assert (await http.get(shelf)).json() == {
            "materials": [{**pin, "name": "指定版本"}]
        }
        assert await counts(db) == before
        answer = BODY | {
            "source_session": sid,
            "source_event": event,
            "source_materials": [pin],
        }
        for invalid in [
            {"source_event": None},
            {"source_event": pin["material_id"]},
            {"source_materials": [pin, pin]},
        ]:
            assert (await http.post(url, json=answer | invalid)).status_code == 409
        assert reads == ["shelf"]
        available = False
        assert (await http.post(url, json=answer)).status_code == 409
        assert await counts(db) == before
        available = True
        one, two = await asyncio.gather(
            http.post(url, json=answer), http.post(url, json=answer)
        )
        assert one.status_code == two.status_code == 201 and one.json() == two.json()
        assert one.json()["session_id"] != sid
        after = await counts(db)
        assert after[:3] == (2, 1, 1)
        available = False
        amount = len(reads)
        saved = await http.get("/api/workbench/find-expert/" + one.json()["task_id"])
        assert saved.json()["source_materials"] == [pin]
        assert (await http.post(url, json=answer)).json() == one.json()
        assert (
            await http.post(url, json=answer | {"source_materials": []})
        ).status_code == 409
        assert len(reads) == amount and await counts(db) == after
        assert (await http.get("/api/workbench/sessions/" + sid)).json()[
            "session"
        ] == original
        async with db() as tx:
            repo = WorkbenchRepository(tx)
            linked = await repo.get_session(one.json()["session_id"])
            assert linked["kind"] == "expert" and str(linked["project_id"]) == pid
            task = await repo.get_task(one.json()["task_id"])
            assert task["original_input"]["input"] == {
                "text": BODY["question"],
                "source_event": event,
                "source_session": sid,
                "source_materials": [pin],
            }
            links = await repo.list_record_events(
                session_id=sid, types=("expert/delegation",)
            )
            assert (
                len(links) == 1
                and links[0]["payload"]["match_task_id"] == one.json()["task_id"]
            )
            assert "未勾选的历史内容" not in str(task)
            assert str((await repo.get_session(sid))["wheel"]) == "user"
            web = WorkbenchRepository(tx, browser_view=True)
            before_scope = await web.browser_event_scope(sid, owner_actor_id=A)
            assert any(
                row["type"] == "expert/delegation"
                for row in await web.list_events(session_id=sid)
            )
            await tx.execute(
                text(
                    "update workbench_projects set owner_actor_id=:owner where id=:pid"
                ),
                {"pid": pid, "owner": B},
            )
            assert not any(
                row["type"] == "expert/delegation"
                for row in await web.list_events(session_id=sid)
            )
            assert await web.browser_event_scope(sid, owner_actor_id=A) != before_scope
            await tx.rollback()


async def test_source_access_rechecked_after_directory_lookup(
    make_client, db, monkeypatch
):
    original = Registry.planning_versions
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env)).json()["id"]
        sid, event = await source_question(db)
        url = f"/api/workbench/projects/{pid}/find-expert"
        before = await counts(db)

        async def revoke(*args, **kwargs):
            page = await original(*args, **kwargs)
            async with db() as tx:
                await tx.execute(
                    text(
                        "update workbench_sessions set archived_at=now() where id=:sid"
                    ),
                    {"sid": sid},
                )
                await tx.commit()
            return page

        monkeypatch.setattr(Registry, "planning_versions", revoke)
        response = await http.post(
            url, json=BODY | {"source_session": sid, "source_event": event}
        )
        assert response.status_code == 404
        assert await counts(db) == before
