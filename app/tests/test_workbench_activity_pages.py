"""Business activity, stable continuation and account scope of the navigation lists."""

import uuid
from datetime import datetime

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import db as db
from test_workbench_routes import A, B
from test_workbench_routes import make_client as make_client

pytestmark = pytest.mark.usefixtures("builtin_packs_on_offer")

PROJECTS = "/api/workbench/projects"
SESSIONS = "/api/workbench/sessions"


async def empty(http, title):
    r = await http.post(
        PROJECTS, json={"title": title, "request_id": str(uuid.uuid4())}
    )
    assert r.status_code == 201
    return r.json()["id"]


async def chat(http, project_id=None):
    r = await http.post(
        SESSIONS, json={"kind": "chat", "title": "同名", "project_id": project_id}
    )
    assert r.status_code == 201
    return r.json()["session_id"]


async def test_tied_projects_and_sessions_across_scoped_pages(make_client, db):
    async with make_client(A) as http:
        await http.seed_sandbox()
        ids = [await empty(http, str(i)) for i in range(3)]
        chats = [await chat(http, ids[0]) for _ in range(3)]
        free = await chat(http)
        async with db() as session:
            for table in ("projects", "sessions", "session_events"):
                await session.execute(
                    text(
                        f"update workbench_{table} set created_at='2026-01-02 01:00:00+00'"
                    )
                )
            await session.commit()
        for path, key, query, expected in (
            (PROJECTS, "projects", {}, ids),
            (SESSIONS, "sessions", {"project_id": ids[0]}, chats),
        ):
            first = (await http.get(path, params={**query, "limit": 2})).json()
            assert len(first[key]) == 2
            assert first["actor_id"] == A and first["cursor"] is None
            cursor = first["next_cursor"]
            assert cursor
            assert first["filters"] == (
                {"include_archived": False}
                if key == "projects"
                else {"without_project": False, **query}
            )
            second = (
                await http.get(path, params={**query, "limit": 2, "cursor": cursor})
            ).json()
            assert second["cursor"] == cursor and second["next_cursor"] is None
            assert [r["id"] for r in first[key] + second[key]] == sorted(
                expected, reverse=True
            )
            assert (
                await http.get(path, params={**query, "cursor": cursor})
            ).status_code == 422
            assert (
                await http.get(path, params={**query, "limit": 2, "cursor": "bad"})
            ).status_code == 422
            assert (
                await http.get(
                    SESSIONS,
                    params={"limit": 2, "cursor": cursor, "without_project": True},
                )
            ).status_code == 422
        loose = (
            await http.get(SESSIONS, params={"without_project": True, "limit": 1})
        ).json()
        assert [r["id"] for r in loose["sessions"]] == [free]
        assert loose["next_cursor"] is None
        top = (await http.get(SESSIONS, params={"limit": 1})).json()
        assert top["sessions"][0]["id"] == max([free, *chats])
        assert (await http.get(SESSIONS, params={"limit": 0})).status_code == 422
    async with make_client(B) as other:
        assert (
            await other.get(SESSIONS, params={"limit": 1, "cursor": top["next_cursor"]})
        ).status_code == 422
        assert (await other.get(SESSIONS, params={"limit": 1})).json()["sessions"] == []


async def test_existing_business_activity_and_empty_project_survive_reads(
    make_client, db
):
    async with make_client(A) as http:
        await http.seed_sandbox()
        old = await empty(http, "old")
        first = await chat(http, old)
        last = await chat(http, old)
        newer = await empty(http, "empty")
        hidden = await empty(http, "archived")
        await chat(http, hidden)
        assert (
            await http.patch(f"{PROJECTS}/{hidden}", json={"archived": True})
        ).status_code == 200
        async with db() as session:
            await session.execute(
                text("""
                update workbench_sessions set last_active_at=now()+interval '10 days' where id=:last
            """),
                {"last": last},
            )
            at = await session.scalar(
                text("""
                insert into workbench_session_events (id,session_id,cursor,kind,event_type,payload)
                values(gen_random_uuid(),:first,100,'turn','turn/completed','{}') returning created_at
            """),
                {"first": first},
            )
            await session.execute(
                text("""
                insert into workbench_session_events (id,session_id,cursor,kind,event_type,payload,created_at)
                values(gen_random_uuid(),:last,100,'session','session/thread_started','{}',now()+interval '1 day')
            """),
                {"last": last},
            )
            await session.commit()
        for _ in range(2):
            projects = (await http.get(PROJECTS)).json()["projects"]
            assert [p["id"] for p in projects] == [old, newer]
            assert projects[1]["last_active_at"] == projects[1]["created_at"]
            sessions = (await http.get(SESSIONS)).json()["sessions"]
            assert [s["id"] for s in sessions] == [first, last]
            assert datetime.fromisoformat(projects[0]["last_active_at"]) == at
            assert datetime.fromisoformat(sessions[0]["last_active_at"]) == at
            assert (await http.get(f"{PROJECTS}/{old}")).status_code == 200
            assert (await http.get(f"{SESSIONS}/{last}")).status_code == 200
