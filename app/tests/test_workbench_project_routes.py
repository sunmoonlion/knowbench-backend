"""项目与对话的接口（PRD/apps/investment.md 的 AT-INV-*）：真数据库，依赖覆盖注入身份。"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import db as db  # noqa: F401
from test_workbench_routes import A, B
from test_workbench_routes import make_client as make_client  # noqa: F401

pytestmark = pytest.mark.usefixtures("builtin_packs_on_offer")

ROOT = "/home/u/research"


async def finish_thread_setup(db, sid):
    async with db() as session:
        command = await session.scalar(
            text("""
            update workbench_commands set status='done',finished_at=now()
            where session_id=:sid and status='pending' and kind='session.start_thread'
            returning id
        """),
            {"sid": sid},
        )
        assert command is not None
        await session.commit()


async def machine(http, *, sandbox=True):
    env = (
        await http.post(
            "/api/workbench/environments",
            json={"name": "pc", "roots": [ROOT, "/home/u/notes"]},
        )
    ).json()["environment_id"]
    await http.seed_directory_reader(env)
    if sandbox:
        await http.seed_sandbox()
    return env


async def project(http, env, path="hengrui", **more):
    made = await http.post(
        "/api/workbench/projects",
        json={
            "request_id": str(uuid.uuid4()),
            "title": more.pop("title", path.split("/")[-1]),
        },
    )
    assert made.status_code == 201
    return await http.put(
        "/api/workbench/projects/" + made.json()["id"] + "/directory",
        json={"environment_id": env, "workspace_root": ROOT, "path": path, **more},
    )


async def test_workspace_then_project_then_conversations(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        env = await machine(http)
        spaces = (await http.get("/api/workbench/workspaces")).json()
        assert spaces["contract_version"] == 2
        assert [w["root"] for w in spaces["workspaces"]] == [ROOT, "/home/u/notes"]
        assert spaces["workspaces"][0]["environment_id"] == env

        created = await project(http, env, "2025/恒瑞医药")
        assert created.status_code == 200
        assert created.json()["directory_status"] == "verified"
        made = created.json()
        assert made["directory"] == "/home/u/research/2025/恒瑞医药"
        assert made["title"] == "恒瑞医药"

        chat = await http.post(
            "/api/workbench/sessions", json={"kind": "chat", "project_id": made["id"]}
        )
        work = await http.post(
            "/api/workbench/sessions",
            json={"kind": "work", "project_id": made["id"], "title": "整理年报"},
        )
        free = await http.post("/api/workbench/sessions", json={"kind": "chat"})
        assert [r.status_code for r in (chat, work, free)] == [201, 201, 201]
        assert free.json()["project_id"] is None

        seen = (await http.get(f"/api/workbench/projects/{made['id']}")).json()
        assert seen["project"]["id"] == made["id"] and seen["active_task_id"] is None
        assert {(c["kind"], c["title"]) for c in seen["conversations"]} == {
            ("chat", None),
            ("work", "整理年报"),
        }
        url = f"/api/workbench/projects/{made['id']}"
        result = (await http.get(url, params={"title": "年报", "kind": "work"})).json()
        assert result["filters"] == {"title": "年报", "kind": "work"}
        assert [s["id"] for s in result["conversations"]] == [work.json()["session_id"]]
        assert not (
            await http.get(url, params={"title": "年报", "kind": "chat"})
        ).json()["conversations"]
        assert (await http.get(url, params={"kind": "other"})).status_code == 422
        listed = (await http.get("/api/workbench/projects")).json()["projects"]
        assert [(p["path"], p["conversations"]) for p in listed] == [
            ("2025/恒瑞医药", 2)
        ]
        inside = await http.get(
            "/api/workbench/sessions", params={"project_id": made["id"]}
        )
        outside = await http.get(
            "/api/workbench/sessions", params={"without_project": "true"}
        )
        assert len(inside.json()["sessions"]) == 2
        assert [s["id"] for s in outside.json()["sessions"]] == [
            free.json()["session_id"]
        ]
        view = await http.get(f"/api/workbench/sessions/{work.json()['session_id']}")
        session = view.json()["session"]
        assert (session["kind"], session["title"]) == ("work", "整理年报")
        assert session["project_id"] == made["id"]
    # 每段新对话都排了「起一条线」的命令
    async with db() as s:
        kinds = (
            (await s.execute(text("select kind from workbench_commands")))
            .scalars()
            .all()
        )
    assert kinds == ["session.start_thread"] * 3


async def test_work_needs_a_project_and_a_sandbox(make_client, db):  # noqa: F811
    """AT-INV-04"""
    async with make_client(A) as http:
        await machine(http, sandbox=False)
        none = await http.post("/api/workbench/sessions", json={"kind": "chat"})
        assert none.status_code == 409 and none.json()["code"] == "no_sandbox"
    async with make_client(B) as http:
        await machine(http)
        refused = await http.post("/api/workbench/sessions", json={"kind": "work"})
        assert refused.status_code == 409
        assert refused.json()["code"] == "project_required"
        for body in (
            {"kind": "talk"},
            {"kind": "chat", "project_root": "/home/u/research/x"},
            {"kind": "chat", "thread_settings": {"sandbox": "danger-full-access"}},
            {},
            {"environment_id": "x"},
        ):
            bad = await http.post("/api/workbench/sessions", json=body)
            assert bad.status_code == 422, body


@pytest.mark.parametrize("path", ["../elsewhere", "/etc", "a/../b", "C:\\x", "a\\b"])
async def test_a_project_cannot_leave_its_workspace(make_client, db, path):  # noqa: F811
    """AT-INV-05"""
    async with make_client(A) as http:
        env = await machine(http)
        refused = await project(http, env, path)
        assert refused.status_code == 400
        assert refused.json()["code"] == "project_path_invalid"
        (unbound,) = (await http.get("/api/workbench/projects")).json()["projects"]
        assert unbound["directory"] is None and unbound["environment_id"] is None


async def test_project_rules_over_http(make_client, db):  # noqa: F811
    async with make_client(A) as http:
        env = await machine(http)
        first = (await project(http, env)).json()
        second = await http.post(
            "/api/workbench/projects",
            json={"title": "同一目录", "request_id": str(uuid.uuid4())},
        )
        second_path = "/api/workbench/projects/" + second.json()["id"]
        again = await http.put(
            second_path + "/directory",
            json={"environment_id": env, "workspace_root": ROOT, "path": "hengrui"},
        )
        assert again.status_code == 409 and again.json()["code"] == "project_exists"
        outside = await http.put(
            second_path + "/directory",
            json={"environment_id": env, "workspace_root": "/home/u", "path": "x"},
        )
        assert outside.status_code == 400
        assert outside.json()["code"] == "root_outside_whitelist"
        extra = await http.put(
            second_path + "/directory",
            json={
                "environment_id": env,
                "workspace_root": ROOT,
                "path": "y",
                "owner_actor_id": B,
            },
        )
        assert extra.status_code == 422
        assert (await http.get(second_path)).json()["project"][
            "directory_status"
        ] == "unbound"
        assert (await http.delete(second_path)).status_code == 204

        path = f"/api/workbench/projects/{first['id']}"
        renamed = await http.patch(path, json={"title": " 恒瑞  研究 "})
        assert renamed.status_code == 200 and renamed.json()["title"] == "恒瑞 研究"
        assert (await http.patch(path, json={})).status_code == 422
        archived = await http.patch(path, json={"archived": True})
        assert archived.json()["archived"] is True
        refused = await http.post(
            "/api/workbench/sessions", json={"kind": "work", "project_id": first["id"]}
        )
        assert refused.status_code == 409
        assert refused.json()["code"] == "project_archived"
        assert (await http.get("/api/workbench/projects")).json()["projects"] == []
        kept = await http.get(
            "/api/workbench/projects", params={"include_archived": "true"}
        )
        assert len(kept.json()["projects"]) == 2
        restored = await http.patch(path, json={"archived": False})
        assert restored.json()["archived"] is False


async def test_a_chat_is_put_into_a_project_becomes_work_and_is_renamed(
    make_client,  # noqa: F811
    db,  # noqa: F811
):
    """AT-INV-06、AT-INV-07 的账"""
    async with make_client(A) as http:
        env = await machine(http)
        one, two = (
            (await project(http, env, "a")).json(),
            (await project(http, env, "b")).json(),
        )
        sid = (
            await http.post("/api/workbench/sessions", json={"kind": "chat"})
        ).json()["session_id"]
        early = await http.post(
            f"/api/workbench/sessions/{sid}/kind", json={"kind": "work"}
        )
        assert early.status_code == 422  # unreviewed legacy body
        ask = await http.post(
            f"/api/workbench/sessions/{sid}/handover",
            json={
                "idempotency_key": "k-0000-0001",
                "profile_id": "DATA_QUERY",
                "original_input": {"text": "毛利率"},
                "budget_limit": "2",
            },
        )
        assert (
            ask.status_code == 409
            and ask.json()["code"] == "conversation_change_refused"
        )

        attached = await http.post(
            f"/api/workbench/sessions/{sid}/project", json={"project_id": one["id"]}
        )
        assert attached.status_code == 200
        assert attached.json()["project_id"] == one["id"]
        assert attached.json()["project_root"] is None
        assert attached.json()["environment_id"] is None
        moved = await http.post(
            f"/api/workbench/sessions/{sid}/project", json={"project_id": two["id"]}
        )
        assert moved.status_code == 409
        assert moved.json()["code"] == "conversation_change_refused"

        back = await http.post(
            f"/api/workbench/sessions/{sid}/kind", json={"kind": "chat"}
        )
        assert back.status_code == 422  # 工作不转回聊天，接口上就没有这个写法
        await finish_thread_setup(db, sid)
        reviewed = await http.get(
            f"/api/workbench/sessions/{sid}/work-preview",
            params={"project_id": one["id"]},
        )
        assert reviewed.status_code == 200, reviewed.text
        worked = await http.post(
            f"/api/workbench/sessions/{sid}/kind", json=reviewed.json()
        )
        assert worked.status_code == 200 and worked.json()["kind"] == "work"
        assert worked.json()["project_root"] == "/home/u/research/a"

        named = await http.patch(
            f"/api/workbench/sessions/{sid}", json={"title": "恒瑞的盈利"}
        )
        assert named.json()["title"] == "恒瑞的盈利"
        cleared = await http.patch(
            f"/api/workbench/sessions/{sid}", json={"title": " "}
        )
        assert cleared.json()["title"] is None


async def test_the_two_rules_over_http(make_client, db):  # noqa: F811
    """一个项目一个专家；专家在时别的对话可以聊天、不可以工作。AT-INV-13"""
    body = {
        "profile_id": "DATA_QUERY",
        "original_input": {"text": "毛利率"},
        "budget_limit": "2",
    }
    async with make_client(A) as http:
        env = await machine(http)
        made = (await project(http, env)).json()

        async def new(kind):
            created = await http.post(
                "/api/workbench/sessions", json={"kind": kind, "project_id": made["id"]}
            )
            return created.json()["session_id"]

        handed, working, chatting = (
            await new("expert"),
            await new("work"),
            await new("chat"),
        )
        first = await http.post(
            f"/api/workbench/sessions/{handed}/handover",
            json={**body, "idempotency_key": "k-0000-0001"},
        )
        assert first.status_code == 201
        another = await new("expert")
        second = await http.post(
            f"/api/workbench/sessions/{another}/handover",
            json={**body, "idempotency_key": "k-0000-0002"},
        )
        # 同一项目第二位专家排队，不再拒绝（0017：一次一位，其余排队）
        assert second.status_code == 201
        assert second.json()["queued_behind"] == first.json()["task_id"]

        async def say(sid):
            return await http.post(
                f"/api/workbench/sessions/{sid}/turns", json={"text": "继续"}
            )

        held = await say(handed)
        assert held.status_code == 409 and held.json()["code"] == "wheel_held_by_other"
        blocked = await say(working)
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "project_held_by_expert"
        assert (await say(chatting)).status_code == 202
        seen = (await http.get(f"/api/workbench/projects/{made['id']}")).json()
        assert seen["active_task_id"] == first.json()["task_id"]
        assert seen["commissions"][0]["question"] == "毛利率"
        assert "tasks" not in seen and len(seen["commissions"]) == 2
        assert {row["id"] for row in seen["commissions"]} == {
            first.json()["task_id"],
            second.json()["task_id"],
        }
        assert seen["active_commission_id"] == first.json()["task_id"]
        entries = f"/api/workbench/projects/{made['id']}/sessions/{handed}/commissions"
        opened = (await http.get(entries)).json()
        assert opened["selected"]["id"] == seen["active_commission_id"]
        assert (
            await http.get(entries, params={"selected": second.json()["task_id"]})
        ).status_code == 404
        location = f"/api/workbench/tasks/{first.json()['task_id']}/location"
        for _ in range(2):
            assert (await http.get(location)).json() == {
                "actor_id": A,
                "task_id": first.json()["task_id"],
                "session_id": handed,
                "kind": "expert",
                "project_id": made["id"],
                "commission_id": first.json()["task_id"],
            }
        assert (
            await http.get("/api/workbench/tasks/invalid/location")
        ).status_code == 422
        busy = await http.patch(
            f"/api/workbench/projects/{made['id']}", json={"archived": True}
        )
        assert busy.status_code == 409 and busy.json()["code"] == "project_busy"

        cancelled = await http.post(
            f"/api/workbench/tasks/{first.json()['task_id']}/cancel"
        )
        assert cancelled.status_code in (200, 202)
        # 排队的第二位自动开始：它那段对话的方向盘到了专家手里；聊天照常
        assert (await say(working)).json()["code"] == "project_held_by_expert"
        taken = await say(another)
        assert (
            taken.status_code == 409 and taken.json()["code"] == "wheel_held_by_other"
        )
        assert (await say(chatting)).status_code == 202
        seen = (await http.get(f"/api/workbench/projects/{made['id']}")).json()
        assert seen["active_task_id"] == second.json()["task_id"]
    async with make_client(B) as other:
        assert (await other.get(location)).status_code == 404


@pytest.mark.parametrize("parent", ["session", "project"])
async def test_legacy_link_does_not_follow_a_same_name_replacement(
    make_client, db, parent
):
    async with make_client(A) as http:
        env = await machine(http)
        made = (await project(http, env, "legacy", title="同名")).json()
        await project(http, env, "other", title="同名")
        session = (
            await http.post(
                "/api/workbench/sessions",
                json={"kind": "expert", "project_id": made["id"]},
            )
        ).json()["session_id"]
        start = await http.post(
            f"/api/workbench/sessions/{session}/handover",
            json={
                "profile_id": "DATA_QUERY",
                "original_input": {"text": "毛利率"},
                "budget_limit": "2",
                "idempotency_key": "k-0000-0001",
            },
        )
        assert start.status_code == 201
        task = start.json()["task_id"]
        assert (await http.post(f"/api/workbench/tasks/{task}/cancel")).status_code in (
            200,
            202,
        )
        ref = f"/api/workbench/tasks/{task}/location"
        assert (await http.get(ref)).json()["project_id"] == made["id"]
        archived = (
            f"sessions/{session}" if parent == "session" else f"projects/{made['id']}"
        )
        assert (await http.delete("/api/workbench/" + archived)).status_code == 204
        assert (await http.get(ref)).status_code == 404
        if parent == "project":
            assert (
                await http.patch("/api/workbench/" + archived, json={"archived": False})
            ).status_code == 200
            assert (await http.get(ref)).json()["commission_id"] == task


async def test_nobody_reaches_somebody_elses_projects_or_conversations(
    make_client,  # noqa: F811
    db,  # noqa: F811
):
    """AT-INV-15"""
    async with make_client(A) as http:
        env = await machine(http)
        made = (await project(http, env)).json()
        sid = (
            await http.post(
                "/api/workbench/sessions",
                json={"kind": "work", "project_id": made["id"]},
            )
        ).json()["session_id"]
        free = (
            await http.post("/api/workbench/sessions", json={"kind": "chat"})
        ).json()["session_id"]
    async with make_client(B) as http:
        other_env = await machine(http)
        assert (await http.get("/api/workbench/projects")).json()["projects"] == []
        assert (await http.get("/api/workbench/sessions")).json()["sessions"] == []
        for method, path, body in [
            ("GET", f"/api/workbench/projects/{made['id']}", None),
            ("PATCH", f"/api/workbench/projects/{made['id']}", {"title": "x"}),
            ("PATCH", f"/api/workbench/projects/{made['id']}", {"archived": True}),
            ("GET", f"/api/workbench/sessions?project_id={made['id']}", None),
            (
                "POST",
                "/api/workbench/sessions",
                {"kind": "chat", "project_id": made["id"]},
            ),
            ("PATCH", f"/api/workbench/sessions/{sid}", {"title": "x"}),
            (
                "GET",
                f"/api/workbench/sessions/{sid}/work-preview?project_id={made['id']}",
                None,
            ),
            (
                "POST",
                f"/api/workbench/sessions/{free}/project",
                {"project_id": made["id"]},
            ),
            ("GET", f"/api/workbench/projects/{uuid.uuid4()}", None),
            ("GET", "/api/workbench/projects/not-a-uuid", None),
        ]:
            response = await http.request(method, path, json=body)
            assert response.status_code == 404, (method, path, response.text)
        # 在别人的机器上建项目也不行
        empty = await http.post(
            "/api/workbench/projects",
            json={"title": "我的项目", "request_id": str(uuid.uuid4())},
        )
        stolen = await http.put(
            "/api/workbench/projects/" + empty.json()["id"] + "/directory",
            json={"environment_id": env, "workspace_root": ROOT, "path": "x"},
        )
        assert stolen.status_code == 404
        # 自己的聊天放不进别人的项目
        mine = (
            await http.post("/api/workbench/sessions", json={"kind": "chat"})
        ).json()["session_id"]
        refused = await http.post(
            f"/api/workbench/sessions/{mine}/project", json={"project_id": made["id"]}
        )
        assert refused.status_code == 404 and other_env != env


async def test_the_experts_on_offer(make_client, db):  # noqa: F811
    """AT-INV-17、AT-INV-19"""
    async with make_client(A) as http:
        got = await http.get("/api/workbench/packs")
        assert got.status_code == 200
        body = got.json()
        assert body["contract_version"] == 2
        assert body["budget"] == {"currency": "CNY", "default": None}
        assert [p["name"] for p in body["packs"]] == [
            "问数",
            "财报体检",
            "财务分析与预测",
        ]
        # 筹备中的那位看得见、请不了（所有者 2026-10-13 定先占位）
        assert [p["status"] for p in body["packs"]] == ["ready", "ready", "ready"]
        assert "method" not in got.text and "Reply with ONE JSON" not in got.text

        one = await http.get("/api/workbench/packs/FIN_REVIEW")
        assert one.status_code == 200
        assert len(one.json()["pack"]["steps"]) == 7

        # 只给我们自己测机制用的，不给用户看
        assert (await http.get("/api/workbench/packs/SMOKE")).status_code == 404
        assert (await http.get("/api/workbench/packs/NOPE")).status_code == 404


async def test_remove_conversation_and_project_hide_them_but_keep_history(
    make_client, db
):  # noqa: F811
    async with make_client(A) as http:
        env = await machine(http)
        made = (await project(http, env, "wuxi")).json()
        kept = (
            await http.post(
                "/api/workbench/sessions",
                json={"kind": "work", "project_id": made["id"], "title": "留着"},
            )
        ).json()
        gone_response = await http.post(
            "/api/workbench/sessions",
            json={"kind": "chat", "project_id": made["id"], "title": "删掉"},
        )
        assert gone_response.status_code == 201, gone_response.json()
        gone = gone_response.json()
        # 对话：删掉之后清单、项目页都不再列，但记录还在、直接打开还能看
        assert (
            await http.delete(f"/api/workbench/sessions/{gone['session_id']}")
        ).status_code == 204
        listed = {
            c["id"]
            for c in (await http.get("/api/workbench/sessions")).json()["sessions"]
        }
        assert kept["session_id"] in listed and gone["session_id"] not in listed
        seen = (await http.get(f"/api/workbench/projects/{made['id']}")).json()
        assert [c["id"] for c in seen["conversations"]] == [kept["session_id"]]
        assert (
            await http.get(f"/api/workbench/sessions/{gone['session_id']}")
        ).status_code == 200
        rows = (await http.get("/api/workbench/projects")).json()["projects"]
        assert next(p for p in rows if p["id"] == made["id"])["conversations"] == 1
        # 项目：删掉 = 从工作台移除（归档），清单不再列；勾「含归档」还能找回
        assert (
            await http.delete(f"/api/workbench/projects/{made['id']}")
        ).status_code == 204
        rows = (await http.get("/api/workbench/projects")).json()["projects"]
        assert all(p["id"] != made["id"] for p in rows)
        rows = (await http.get("/api/workbench/projects?include_archived=true")).json()[
            "projects"
        ]
        assert next(p for p in rows if p["id"] == made["id"])["archived"] is True
        # 已删的对话不能再删一遍到别人头上：别的用户看不见
    async with make_client(B) as other:
        assert (
            await other.delete(f"/api/workbench/sessions/{kept['session_id']}")
        ).status_code == 404
        assert (
            await other.delete(f"/api/workbench/projects/{made['id']}")
        ).status_code == 404


async def test_refused_archive_keeps_original_title(make_client, db):
    async with make_client(A) as http:
        env = await machine(http)
        made = (await project(http, env)).json()
        path = f"/api/workbench/projects/{made['id']}"
        created = await http.post(
            "/api/workbench/sessions", json={"kind": "expert", "project_id": made["id"]}
        )
        assert created.status_code == 201
        session = created.json()["session_id"]
        task = await http.post(
            f"/api/workbench/sessions/{session}/handover",
            json={
                "profile_id": "DATA_QUERY",
                "original_input": {"text": "测试"},
                "budget_limit": "2",
                "idempotency_key": "project-patch-0001",
            },
        )
        assert task.status_code == 201
        changed = await http.patch(
            path, json={"title": "修改后的名称", "archived": True}
        )
        assert changed.status_code == 409
        state = (await http.get(path)).json()["project"]
        assert state["title"] == made["title"]
        assert state["archived"] is False


async def test_new_project_only_needs_a_name_and_recognizes_the_original_request(
    make_client, db
):  # noqa: F811
    url = "/api/workbench/projects"
    body = {"request_id": str(uuid.uuid4()), "title": "  同名  项目  "}
    async with make_client(A) as http:
        for bad in (
            {"title": "only"},
            {**body, "title": "   "},
            {**body, "title": "x" * 201},
            {**body, "owner_actor_id": B},
            {**body, "request_id": "bad"},
            {**body, "environment_id": str(uuid.uuid4())},
        ):
            assert (await http.post(url, json=bad)).status_code == 422
        assert (await http.get(url)).json()["projects"] == []
        first, retry = await asyncio.gather(
            http.post(url, json=body), http.post(url, json=body)
        )
        assert first.status_code == retry.status_code == 201
        project = first.json()
        assert retry.json()["id"] == project["id"]
        assert project["title"] == "同名 项目"
        assert project["directory_status"] == "unbound"
        assert all(
            project[k] is None
            for k in [
                "environment_id",
                "environment_name",
                "workspace_root",
                "path",
                "directory",
            ]
        )
        assert all("digest" not in k and "request_id" not in k for k in project)
        p = url + "/" + project["id"]
        lookup = url + "/requests/" + body["request_id"]
        assert (await http.get(lookup)).json() == {
            "id": project["id"],
            "title": project["title"],
            "archived": False,
        }
        assert (await http.post(url, json={**body, "title": "异文"})).status_code == 409
        other = (
            await http.post(url, json={**body, "request_id": str(uuid.uuid4())})
        ).json()
        assert other["id"] != project["id"]
        assert len((await http.get(url)).json()["projects"]) == 2
        opened = (await http.get(p)).json()
        assert opened["conversations"] == opened["commissions"] == []
        assert opened["project"]["directory_status"] == "unbound"
        assert (
            await http.patch(p, json={"title": "改名", "archived": True})
        ).status_code == 200
        replay = (await http.post(url, json=body)).json()
        assert (replay["id"], replay["title"], replay["archived"]) == (
            project["id"],
            "改名",
            True,
        )
        assert len((await http.get(url)).json()["projects"]) == 1
        assert (await http.patch(p, json={"archived": False})).status_code == 200
    async with make_client(B) as http:
        assert (await http.get(p)).status_code == 404
        assert (await http.get(lookup)).status_code == 404
        assert (await http.get(url)).json()["projects"] == []
        assert (await http.post(url, json=body)).json()["id"] != project["id"]
    async with db() as session:
        for table in (
            "environments",
            "sandboxes",
            "sessions",
            "tasks",
            "commands",
            "budget_ledger",
        ):
            assert not await session.scalar(
                text("select count(*) from workbench_" + table)
            )


async def test_chat_within_project_has_no_file_scope_and_binding_requires_a_verified_directory(
    make_client, db
):  # noqa: F811
    from app.interfaces.endpoints.workbench_routes import optional_agent_service

    url = "/api/workbench/projects"
    async with make_client(A) as http:
        old = {"workspace_root": ROOT, "environment_id": str(uuid.uuid4()), "path": "d"}
        assert (await http.post(url, json=old)).status_code == 422
        assert (await http.get(url)).json()["projects"] == []
        item = (
            await http.post(
                url, json={"request_id": str(uuid.uuid4()), "title": "只有名字"}
            )
        ).json()
        pid = item["id"]
        bind = url + "/" + pid + "/directory"
        await http.seed_sandbox()
        answer = await http.post(
            "/api/workbench/sessions", json={"kind": "chat", "project_id": pid}
        )
        assert answer.status_code == 201
        session = "/api/workbench/sessions/" + answer.json()["session_id"]
        assert (
            await http.get(session + "/work-preview", params={"project_id": pid})
        ).status_code == 409
        assert (
            await http.post(
                session + "/handover",
                json={
                    "idempotency_key": "not-authorized",
                    "profile_id": "DATA_QUERY",
                    "original_input": {"text": "x"},
                },
            )
        ).status_code == 409
        env = await machine(http, sandbox=False)
        body = {**old, "environment_id": env}
        reader = make_client.app.dependency_overrides.pop(optional_agent_service)
        assert (await http.put(bind, json=body)).status_code == 409
        make_client.app.dependency_overrides[optional_agent_service] = reader
        assert (await http.put(bind, json=body)).status_code == 200
        first = (await http.get(url + "/" + pid)).json()["project"]
        assert first["directory"] == ROOT + "/d"
        assert first["directory_status"] == "verified"
        again = (await http.put(bind, json=body)).json()
        assert again["directory_verified_at"] == first["directory_verified_at"]
        assert (
            await http.put(bind, json={**body, "path": "another"})
        ).status_code == 409
        saved = (await http.get(session)).json()["session"]
        assert saved["kind"] == "chat" and saved["project_id"] == pid
        assert saved["environment_id"] is None and saved["project_root"] is None
        async with db() as s:
            assert not await s.scalar(text("select count(*) from workbench_tasks"))
            assert not await s.scalar(
                text("select count(*) from workbench_budget_ledger")
            )
            assert (
                await s.execute(text("select kind from workbench_commands"))
            ).scalars().all() == ["session.start_thread"]
    async with make_client(B) as http:
        assert (await http.put(bind, json=body)).status_code == 404


async def test_unattached_chat_converts_only_with_the_reviewed_scope(make_client, db):
    async with make_client(A) as http:
        env = await machine(http)
        one = (await project(http, env, "a")).json()
        base = "/api/workbench/sessions"
        sid = (await http.post(base, json={"kind": "chat"})).json()["session_id"]
        session = base + "/" + sid
        preview = session + "/work-preview?project_id=" + one["id"]
        busy = await http.get(preview)
        assert busy.status_code == 409 and busy.json()["code"] == "project_busy"
        await finish_thread_setup(db, sid)
        review = await http.get(preview)
        assert review.status_code == 200, review.text
        body = review.json()
        assert body["directory"] == ROOT + "/a"
        assert body["capabilities"] == []
        for key, wrong in [
            ("directory", ROOT),
            ("environment_id", str(uuid.uuid4())),
            ("sandbox_id", str(uuid.uuid4())),
            ("expected_revision", body["expected_revision"] + 1),
            ("capabilities", ["extra"]),
        ]:
            rejected = await http.post(session + "/kind", json={**body, key: wrong})
            assert rejected.status_code == 409
        unchanged = (await http.get(session)).json()["session"]
        assert unchanged["kind"] == "chat" and unchanged["project_id"] is None
        assert (await http.post(session + "/kind", json=body)).status_code == 200
        again = await http.post(session + "/kind", json=body)
        assert again.status_code == 200
        assert (
            again.json()["kind"] == "work" and again.json()["project_id"] == one["id"]
        )
        assert again.json()["state_version"] == body["expected_revision"] + 1
        async with db() as s:
            assert (
                await s.execute(
                    text(
                        "select event_type from workbench_session_events where session_id=:s order by cursor"
                    ),
                    {"s": sid},
                )
            ).scalars().all() == [
                "session/created",
                "session/project_attached",
                "session/kind_changed",
            ]
            assert (
                await s.scalar(
                    text("select count(*) from workbench_commands where session_id=:s"),
                    {"s": sid},
                )
                == 1  # only the original session.start_thread
            )


async def test_direct_handover_never_takes_control_of_the_source_conversation(
    make_client, db
):
    async with make_client(A) as http:
        env = await machine(http)
        pid = (await project(http, env, "untouched")).json()["id"]
        for kind in ("work", "chat"):
            sid = (
                await http.post(
                    "/api/workbench/sessions", json={"project_id": pid, "kind": kind}
                )
            ).json()["session_id"]
            path = "/api/workbench/sessions/" + sid
            original = (await http.get(path)).json()["session"]
            body = {
                "profile_id": "DATA_QUERY",
                "original_input": {"text": "独立委托"},
                "idempotency_key": "direct-attempt-" + kind,
                "budget_limit": "2",
            }
            denied = await http.post(path + "/handover", json=body)
            assert (
                denied.status_code == 409
                and denied.json()["code"] == "conversation_change_refused"
            )
            assert (await http.get(path)).json()["session"] == original
            async with db() as session:
                assert (
                    await session.execute(
                        text(
                            "select kind from workbench_commands where session_id=:sid"
                        ),
                        {"sid": sid},
                    )
                ).scalars().all() == ["session.start_thread"]
                assert [
                    r[0]
                    for r in await session.execute(
                        text(
                            "select event_type from workbench_session_events where session_id=:sid"
                        ),
                        {"sid": sid},
                    )
                ] == ["session/created"]
                for table in (
                    "workbench_tasks",
                    "workbench_budget_ledger",
                    "workbench_task_data",
                ):
                    assert (
                        await session.scalar(text(f"select count(*) from {table}")) == 0
                    )


@pytest.mark.parametrize("kind", ["work", "expert"])
@pytest.mark.parametrize("missing_id", [False, True])
async def test_start_checks_only_the_chosen_machine_and_does_not_queue_when_offline(
    make_client, db, kind, missing_id
):
    async with make_client(A) as http:
        env = await machine(http)
        made = (await project(http, env)).json()
        url = "/api/workbench/sessions"
        args = {"project_id": made["id"], "kind": kind}
        async with db() as s:
            await s.execute(
                text(
                    "update workbench_environments set device_id=null where id=:id"
                    if missing_id
                    else "update workbench_environments set status='offline' where id=:id"
                ),
                {"id": env},
            )
            await s.commit()
        refused = await http.post(url, json=args)
        assert refused.status_code == 409
        assert refused.json()["code"] == "environment_offline"
        detail = (await http.get(f"/api/workbench/projects/{made['id']}")).json()
        assert detail["project"]["online"] is False
        spaces = (await http.get("/api/workbench/workspaces")).json()["workspaces"]
        assert spaces and not any(space["online"] for space in spaces)
        if kind == "work":
            first = await http.post(
                "/api/workbench/turn-requests",
                json={
                    **args,
                    "request_id": str(uuid.uuid4()),
                    "text": "核对原项目",
                },
            )
            assert (
                first.status_code == 409
                and first.json()["code"] == "environment_offline"
            )
        async with db() as s:
            for table in (
                "workbench_turn_requests",
                "workbench_turn_claims",
                "workbench_calls",
                "workbench_sessions",
                "workbench_commands",
                "workbench_budget_ledger",
            ):
                assert not await s.scalar(text(f"select count(*) from {table}"))
        chat = await http.post(url, json={**args, "kind": "chat"})
        assert chat.status_code == 201
        where = await http.get(url + "/" + chat.json()["session_id"])
        assert where.json()["session"]["project_id"] == made["id"]
        assert where.json()["session"]["environment_id"] is None
        assert where.json()["session"]["project_root"] is None


async def test_retry_after_loss_of_access_returns_the_old_turn_but_cannot_start_another(
    make_client, db
):
    async with make_client(A) as http:
        env = await machine(http)
        made = (await project(http, env)).json()
        opened = await http.post(
            "/api/workbench/sessions", json={"kind": "work", "project_id": made["id"]}
        )
        sid = opened.json()["session_id"]
        url = "/api/workbench/sessions/" + sid + "/turns"
        first = {"text": "核对原文", "request_id": "turn-first"}
        sent = await http.post(url, json=first)
        assert sent.status_code == 202
        async with db() as s:
            await s.execute(
                text("update workbench_environments set status='offline' where id=:id"),
                {"id": env},
            )
            await s.commit()
        again = await http.post(url, json=first)
        assert again.status_code == 202 and again.json() == sent.json()
        refused = await http.post(url, json={**first, "request_id": "turn-second"})
        assert (
            refused.status_code == 409
            and refused.json()["code"] == "environment_offline"
        )
        async with db() as s:
            assert (
                await s.scalar(
                    text(
                        "select count(*) from workbench_commands where kind='turn.start'"
                    )
                )
                == 1
            )
            await s.execute(
                text("update workbench_environments set status='online' where id=:id"),
                {"id": env},
            )
            await s.commit()
        resumed = await http.post(url, json={**first, "request_id": "turn-second"})
        assert resumed.status_code == 202
        assert resumed.json()["command_id"] != sent.json()["command_id"]


@pytest.mark.parametrize("status", ["starting", "deleted"])
async def test_cannot_start_on_an_unavailable_sandbox_or_change_an_existing_target(
    make_client, db, status
):
    async with make_client(A) as http:
        await http.seed_sandbox()
        url = "/api/workbench/sessions"
        where = "/api/workbench/sandboxes"
        live = where + "?for_start=true"
        available = (await http.get(live)).json()["sandboxes"]
        assert len(available) == 1 and set(available[0]) == {"id", "status"}
        opened = await http.post(url, json={"kind": "chat"})
        assert opened.status_code == 201
        sid = opened.json()["session_id"]
        async with db() as s:
            await s.execute(
                text(
                    "update workbench_sandboxes set status=:state where owner_actor_id=:owner"
                ),
                {"state": status, "owner": A},
            )
            await s.commit()
        assert (await http.get(live)).json()["sandboxes"] == []
        history = (await http.get(where)).json()["sandboxes"]
        assert len(history) == 1 and history[0]["status"] == status
        rejected = await http.post(url, json={"kind": "chat"})
        assert rejected.status_code == 409 and rejected.json()["code"] == "no_sandbox"
        await http.seed_sandbox(url="ws://other:47800")
        assert (await http.get(live)).json()["sandboxes"][0]["id"] != available[0]["id"]
        old = await http.post(f"{url}/{sid}/turns", json={"text": "仍在原会话"})
        assert old.status_code == 409 and old.json()["code"] == "no_sandbox"
        async with db() as s:
            assert await s.scalar(text("select count(*) from workbench_sessions")) == 1
            assert await s.scalar(text("select count(*) from workbench_commands")) == 1
            assert not await s.scalar(
                text("select count(*) from workbench_budget_ledger")
            )


async def test_claimed_thread_and_first_turn_wait_for_device_before_any_network(
    db, make_client
):
    from test_workbench_ledger_db import OWNER
    from test_workbench_runner_db import FakeAppServer, _close, seed, wait_for

    from app.bootstrap.workbench import build_runner
    from app.infrastructure.workbench.publisher import RedisPublisher
    from app.infrastructure.workbench.repository import WorkbenchRepository

    fake = FakeAppServer()
    await fake.start()
    runner = build_runner(
        db,
        publisher=RedisPublisher(None, "test"),
        runner_id="reconnect",
        poll_seconds=0.05,
    )
    try:
        env, _, sid = await seed(db, fake)
        async with make_client(OWNER) as http, db() as session:
            repo = WorkbenchRepository(session)

            async def disconnect_after_claim(kind):
                async with repo.transaction():
                    await repo.acquire_leases(
                        runner_id=runner.runner_id, ttl_seconds=60
                    )
                    [cmd] = await repo.claim_commands(claimed_by=runner.runner_id)
                    assert cmd["kind"] == kind
                    await repo.set_environment_status(env, "offline")
                before = len(fake.requests)
                await runner._dispatch([cmd])
                assert await runner.run_once() == 0
                assert len(fake.requests) == before
                assert (
                    await session.scalar(
                        text("select status from workbench_commands where id=:id"),
                        {"id": cmd["id"]},
                    )
                    == "pending"
                )
                return cmd

            await disconnect_after_claim("session.start_thread")
            assert not fake.requests
            async with repo.transaction():
                await repo.set_environment_status(env, "online")
            assert await runner.run_once() == 1
            project_id = str((await repo.get_session(sid))["project_id"])
            path = "/api/workbench/turn-requests"
            request = str(uuid.uuid4())
            body = {
                "kind": "work",
                "project_id": project_id,
                "text": "hello",
                "request_id": request,
            }
            response = await http.post(path, json=body)
            assert response.status_code == 202
            first = response.json()
            original = path + "/" + request
            cmd = await disconnect_after_claim("turn.start")
            assert cmd["id"] == first["command_id"]
            held = (await http.get(original)).json()
            assert held["status"] == "device_hold" and held["turn_id"] is None
            assert (await http.post(path, json=body)).json() == first
            assert not any(r["method"] == "turn/start" for r in fake.requests)
            async with repo.transaction():
                await repo.set_environment_status(env, "online")
            assert await runner.run_once() == 1

            async def finished():
                return (await http.get(original)).json()["status"] == "finished"

            assert await wait_for(finished)
            assert (await http.get(original)).json()["command_id"] == cmd["id"]
            assert await runner.run_once() == 0
            assert sum(r["method"] == "turn/start" for r in fake.requests) == 1
    finally:
        await _close(runner)
        await fake.close()


async def test_project_online_tracks_the_original_directory_not_just_the_device(
    make_client, db
):
    async with make_client(A) as http:
        env = await machine(http)
        made = (await project(http, env)).json()
        root = made["workspace_root"]
        for path, available in [(root + "-other", False), (root, True)]:
            async with db() as s:
                await s.execute(
                    text(
                        "update workbench_environments set roots=jsonb_build_array(cast(:path as text)) where id=:env"
                    ),
                    {"env": env, "path": path},
                )
                await s.commit()
            url = "/api/workbench/projects"
            detail = (await http.get(f"{url}/{made['id']}")).json()["project"]
            assert detail["online"] is available
            [row] = (await http.get(url)).json()["projects"]
            assert row["online"] is available
            [space] = (await http.get("/api/workbench/workspaces")).json()["workspaces"]
            assert space["online"] and space["root"] == path
