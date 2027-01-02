"""专家这一面的接口（PRD/apps/investment.md 7.3；AT-INV-08、15、19）：真数据库，依赖覆盖注入身份。"""

from __future__ import annotations

import uuid

import pytest
from internal_task_fixture import seed_task
from sqlalchemy import text
from test_workbench_ledger_db import db as db  # noqa: F401
from test_workbench_project_routes import machine, project
from test_workbench_routes import A, B
from test_workbench_routes import make_client as make_client  # noqa: F401

from app.domain.workbench.errors import (
    EnvironmentOffline,
    IdempotencyConflict,
    NoSandbox,
)
from app.infrastructure.workbench.repository import WorkbenchRepository

pytestmark = pytest.mark.usefixtures("builtin_packs_on_offer")

QUESTION = "恒瑞医药 2023 到 2025 年的盈利能力怎么样？"


async def setup_task(db, pid, key=None, **extra):
    async with db() as s:
        return await seed_task(
            WorkbenchRepository(s),
            owner_actor_id=A,
            project_id=pid,
            question=extra.pop("question", QUESTION),
            idempotency_key=key or str(uuid.uuid4()),
            budget_limit="2",
            **extra,
        )


async def count(db, table):  # noqa: F811
    async with db() as s:
        return (await s.execute(text(f"select count(*) from {table}"))).scalar_one()


async def ready(http):
    env = await machine(http)
    return env, (await project(http, env)).json()["id"]


async def test_internal_task_has_readable_steps(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        _, pid = await ready(http)
        made = await setup_task(db, pid)
        assert made["created"] is True and made["state"] == "RECEIVED"
        assert made["project_id"] == pid

        talk = (await http.get(f"/api/workbench/sessions/{made['session_id']}")).json()[
            "session"
        ]
        assert (
            talk["kind"] == "expert" and talk["project_id"] == pid
        )  # 专家入口建的就是专家对话（0017）
        assert talk["wheel"] == "runtime"
        assert talk["active_task_id"] == made["task_id"]
        assert talk["title"] == "恒瑞医药 2023 到 2025 年的盈利能力怎么样？"

        shown = (await http.get(f"/api/workbench/tasks/{made['task_id']}/steps")).json()
        assert shown["contract_version"] == 2
        assert shown["task"]["question"] == QUESTION
        assert shown["task"]["budget"] == {
            "currency": "CNY",
            "limit": "2.00",
            "used": "0.00",
            "reserved": "0.00",
            "left": "2.00",
            "running": "0.00",
            "spent": "0.00",
            "estimated": True,
        }
        # 刚收到、还没开工：没有正在执行的步骤号，正式步骤都待开始（0c0f7cf，11-04
        # 「排队无虚假步骤」）
        assert shown["position"] is None
        assert [s["status"] for s in shown["steps"]] == ["pending"] * 7
        one = await http.get(f"/api/workbench/tasks/{made['task_id']}/steps/2")
        assert one.status_code == 200
        assert one.json()["step"]["attempts"] == []
        assert "method" not in one.text and "method" not in str(shown)

    async with db() as s:
        (command,) = (
            await s.execute(
                text("select kind, payload from workbench_commands order by created_at")
            )
        ).all()
    assert command[0] == "task.drive"
    assert command[1] == {"task_id": made["task_id"], "control_revision": 0}


async def test_the_same_request_sent_twice_makes_one_conversation(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        _, pid = await ready(http)
        key = "k-same-request-1"
        first = await setup_task(db, pid, key)
        again = await setup_task(db, pid, key, session_id=first["session_id"])
        assert first["task_id"] == again["task_id"] and not again["created"]
        with pytest.raises(IdempotencyConflict):
            await setup_task(
                db, pid, key, session_id=first["session_id"], question="另一个问题"
            )
    assert await count(db, "workbench_sessions") == 1
    assert await count(db, "workbench_tasks") == 1
    assert await count(db, "workbench_commands") == 1


async def test_a_second_expert_in_the_same_project_queues_without_driving(
    make_client, db
):  # noqa: F811
    """0017 专家团：同一项目一次一位。第二位建单、建对话，但不交方向盘、不排驾驶命令，等前一位到终态。"""
    async with make_client(A) as http:
        _, pid = await ready(http)
        first = await setup_task(db, pid)
        second = await setup_task(db, pid)
        assert second["queued_behind"] == first["task_id"]
        talk = (
            await http.get(f"/api/workbench/sessions/{second['session_id']}")
        ).json()["session"]
        assert talk["kind"] == "expert" and talk["wheel"] == "user"
    assert await count(db, "workbench_sessions") == 2
    assert await count(db, "workbench_tasks") == 2
    assert await count(db, "workbench_commands") == 1  # 只有第一位在开车


async def test_a_machine_that_is_offline(make_client, db):  # noqa: F811
    """AT-INV-14 的后端一半"""
    async with make_client(A) as http:
        env, pid = await ready(http)
        async with db() as s:
            await s.execute(
                text(
                    "update workbench_environments set status = 'offline' where id = :e"
                ),
                {"e": env},
            )
            await s.commit()
        with pytest.raises(EnvironmentOffline):
            await setup_task(db, pid)
    assert await count(db, "workbench_sessions") == 0
    assert await count(db, "workbench_tasks") == 0


async def test_internal_task_requires_sandbox(make_client, db):
    async with make_client(A) as http:
        env = await machine(http, sandbox=False)
        pid = (await project(http, env)).json()["id"]
        with pytest.raises(NoSandbox):
            await setup_task(db, pid)
    assert await count(db, "workbench_tasks") == 0
    assert await count(db, "workbench_sessions") == 0


async def test_another_user_cannot_use_or_see_it(make_client, db):  # noqa: F811
    """AT-INV-15"""
    async with make_client(A) as http:
        _, pid = await ready(http)
        made = await setup_task(db, pid)
    async with make_client(B) as http:
        await machine(http)
        for path in ("steps", "steps/1"):
            seen = await http.get(f"/api/workbench/tasks/{made['task_id']}/{path}")
            assert seen.status_code == 404
    assert await count(db, "workbench_tasks") == 1


async def test_the_home_of_the_experts_and_the_to_do_list(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        _, pid = await ready(http)
        made = await setup_task(db, pid)
        home = await http.get("/api/workbench/expert/overview")
        assert home.status_code == 200
        body = home.json()
        assert body["waiting"] == [] and body["returned"] == []
        (running,) = body["running"]
        assert running["task_id"] == made["task_id"]
        assert running["expert"] == "财报体检" and running["question"] == QUESTION
        assert running["position"]["of"] == 7

        todo = await http.get("/api/workbench/interactions")
        assert todo.status_code == 200 and todo.json()["interactions"] == []
        assert (
            await http.get("/api/workbench/interactions?status=nope")
        ).status_code == 422
        missing = await http.get(f"/api/workbench/interactions/{uuid.uuid4()}")
        assert missing.status_code == 404
    async with make_client(B) as http:
        body = (await http.get("/api/workbench/expert/overview")).json()
        assert body["running"] == []


async def test_verification_returns_only_to_the_same_visible_assignment(
    make_client, db, monkeypatch
):
    from app.interfaces.http.web import workbench_expert as routes

    key = str(uuid.uuid4())
    ref = f"knowbench:run:{uuid.uuid4()}"
    reply = dict(
        resolution_id=key,
        revision=1,
        task_ref=ref,
        consumer="fa-1@2",
        items=[dict(status="resolved", reason="display")],
    )
    calls = []

    class Lists:
        async def resolution(self, token, resolution_id, revision):
            calls.append((token, resolution_id, revision))
            return reply

    async def owner():
        return "caller"

    make_client.app.dependency_overrides[routes.get_web_knowbase_token_provider] = (
        lambda: owner
    )
    monkeypatch.setattr(routes, "knowbase_v2", Lists)
    address = f"/api/workbench/verifications/{key}.1.0/location"
    async with make_client(A) as http:
        _, pid = await ready(http)
        made = await setup_task(
            db,
            pid,
            resolution=dict(
                resolution_id=key,
                revision=2,
                consumer=reply["consumer"],
                params={},
                grant_ref=ref,
                status="planning",
                detail={},
            ),
            drive=False,
        )
        before = await count(db, "workbench_task_data")
        assert (
            await http.get(address.replace(key, str(uuid.uuid4())))
        ).status_code == 404
        assert not calls
        result = await http.get(address)
        assert result.status_code == 200, result.text
        assert result.json()["task_id"] == made["task_id"]
        assert result.json()["verification"] == key + ".1.0"
        assert calls == [("caller", key, 1)]
        assert (await http.get(address.replace(".0/", ".1/"))).status_code == 404
        assert (await http.get(address.replace(".1.0/", ".2.0/"))).status_code == 404
        reply["items"][0] = {"status": "unverified", "reason": "access_changed"}
        assert (await http.get(address)).status_code == 404
        reply["items"][0] = {"status": "unverified", "reason": "evidence_changed"}
        reply["task_ref"] = "other"
        assert (await http.get(address)).status_code == 404
        assert await count(db, "workbench_task_data") == before
    observed = len(calls)
    async with make_client(B) as http:
        assert (await http.get(address)).status_code == 404
    assert len(calls) == observed
