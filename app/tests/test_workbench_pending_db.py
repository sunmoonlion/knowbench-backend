"""Pending counts, paging and owner scope share the same PostgreSQL rows."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_native_waits_db import ask, start

from app.application.workbench.expert_desk import ExpertDesk
from app.application.workbench.ledger import Ledger
from app.domain.workbench.ai_roles import NO_AI
from app.domain.workbench.errors import InteractionRejected, NotFound, StaleStateVersion
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.states import TaskState, WaitingReason
from app.infrastructure.workbench.repository import WorkbenchRepository


async def add(repo, sid, *, task_id=None, expires=None):
    token = uuid.uuid4().hex
    iid = await repo.insert_interaction(
        session_id=sid,
        task_id=task_id,
        attempt_id=None,
        kind="question",
        prompt={"title": "Reply here", "subject": {}},
        subject_digest=None,
        token=token,
        target_state_version=None,
        expires_at=expires,
    )
    return iid, token


async def test_owner_is_not_automatically_the_addressee(db):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        async with repo.transaction():
            iid, token = await add(repo, sid)
            await repo.append_event(
                session_id=sid,
                kind="interaction",
                event_type="interaction/opened",
                payload={"interaction_id": iid, "token": token},
            )
            await s.execute(
                text(
                    "update workbench_interactions set audience='service' where id=:i"
                ),
                {"i": iid},
            )
        desk = ExpertDesk(repo)
        assert not (await desk.waiting_page(owner_actor_id=OWNER))["interactions"]
        assert not await repo.list_interactions(session_id=sid)
        assert not any(
            e["type"] == "interaction/opened"
            for e in await repo.list_events(session_id=sid)
        )
        with pytest.raises(NotFound):
            await desk.review(iid, owner_actor_id=OWNER)
        with pytest.raises(NotFound):
            await Ledger(repo).respond_interaction(
                iid, owner_actor_id=OWNER, token=token, response={"answer": "no"}
            )
        assert (
            await s.scalar(
                text("select status from workbench_interactions where id=:i"),
                {"i": iid},
            )
            == "pending"
        )


async def test_more_than_one_hundred_with_tied_deadline_and_changed_cursor(db):
    _, _, sid = await seed(db)
    _, _, other = await seed(db, owner=OTHER)
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        desk = ExpertDesk(repo)
        deadline = datetime.now(UTC) + timedelta(days=2)
        async with repo.transaction():
            session = await repo.get_session(sid, owner_actor_id=OWNER)
            project = str(session["project_id"])
            later, _ = await add(repo, sid, expires=deadline)
            undated, _ = await add(repo, sid)
            await add(repo, other)
            await add(repo, sid, expires=datetime.now(UTC) - timedelta(hours=1))
            tied = [
                await add(repo, sid, expires=deadline - timedelta(days=1))
                for _ in range(101)
            ]
            await s.execute(text("update workbench_interactions set created_at=now()"))
        page = await desk.waiting_page(owner_actor_id=OWNER, limit=50)
        assert page["total"] == 103
        ids = []
        while True:
            assert page["total"] == 103 and len(page["interactions"]) <= 50
            assert page["project_counts"] == {project: 103}
            ids += [row["interaction_id"] for row in page["interactions"]]
            if not page["next"]:
                break
            assert page["next"] == ids[-1] and len(ids) <= 100
            page = await desk.waiting_page(
                owner_actor_id=OWNER, limit=50, after=ids[-1]
            )
        assert ids == sorted(iid for iid, _ in tied) + [later, undated]
        last = await desk.waiting_page(owner_actor_id=OWNER, after=ids[-1])
        assert last["interactions"] == [] and last["project_counts"] == {project: 103}
        await s.execute(
            text("update workbench_interactions set status='cancelled' where id=:id"),
            {"id": ids[49]},
        )
        with pytest.raises(StaleStateVersion):
            await desk.waiting_page(owner_actor_id=OWNER, after=ids[49])
        with pytest.raises(StaleStateVersion):
            await desk.waiting_page(owner_actor_id=OTHER, after=ids[0])


async def test_same_task_keeps_both_actions_separate(db):
    sid, tid, aid = await start(db)
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        a = (await ask(Ledger(repo), tid, aid, "a"))["interaction_id"]
        b = (await ask(Ledger(repo), tid, aid, "b"))["interaction_id"]
        async with repo.transaction():
            await add(repo, sid)
        desk = ExpertDesk(repo)
        first = await desk.waiting_page(owner_actor_id=OWNER, limit=1, expert_only=True)
        second = await desk.waiting_page(
            owner_actor_id=OWNER, limit=1, expert_only=True, after=first["next"]
        )
        assert first["total"] == second["total"] == 2
        entries = first["interactions"] + second["interactions"]
        assert {row["interaction_id"] for row in entries} == {a, b}
        assert {row["where"]["task"]["id"] for row in entries} == {tid}
        assert all("token" not in row and "token_hash" not in row for row in entries)
        assert (await desk.waiting_page(owner_actor_id=OWNER))["total"] == 3


@pytest.mark.parametrize("options", [[], [{"value": "decline", "label": "拒绝"}]])
async def test_unbound_wait_keeps_original_step_and_rejects_any_reply(db, options):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        ledger = Ledger(repo)
        tid = (await ledger.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await ledger.transition(tid, TaskState.VALIDATING)
        await ledger.transition(tid, TaskState.QUEUED)
        attempt = await ledger.open_attempt(
            tid,
            human_role="not_required",
            ai_role=NO_AI,
            step_id="approve",
            step_version="1",
            reserve=Decimal("0.5"),
        )
        opened = await ledger.open_interaction(
            tid,
            kind="tool_approval",
            prompt=InteractionPrompt(title="原申请", question="核对", options=options),
            attempt_id=attempt["attempt_id"],
            waiting_reason=WaitingReason.APPROVAL,
        )
        iid = opened["interaction_id"]
        before = await repo.get_task(tid)
        with pytest.raises(InteractionRejected):
            await ledger.respond_interaction(
                iid,
                token=opened["token"],
                response={"decision": "accept"},
                owner_actor_id=OWNER,
            )
        assert (await repo.get_task(tid))["state_version"] == before["state_version"]
        desk = ExpertDesk(repo)
        full = await desk.review(iid, owner_actor_id=OWNER)
        assert full["status"] == "pending"
        assert full["where"]["origin"] == {"step_id": "approve", "step_version": "1"}
        assert full["where"]["step"] is None
        assert full["attempt_id"] == attempt["attempt_id"]
        (entry,) = (await desk.waiting_page(owner_actor_id=OWNER))["interactions"]
        assert entry["where"] == full["where"]
        assert full["pending"]["options"] == []
        with pytest.raises(InteractionRejected):
            await ledger.respond_interaction(
                iid,
                token=opened["token"],
                response={"decision": "decline"},
                owner_actor_id=OWNER,
            )
        assert (await repo.get_interaction(iid))["status"] == "pending"
        assert (await repo.get_task(tid))["state_version"] == before["state_version"]


async def test_mixed_conversation_does_not_disclose_lab_managed_wait(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        task = await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER)
        async with repo.transaction():
            iid, token = await add(repo, sid, task_id=task["task_id"])
            await repo.append_event(
                session_id=sid,
                kind="interaction",
                event_type="interaction/opened",
                payload={"interaction_id": iid, "token": token},
                task_id=task["task_id"],
            )
            await s.execute(
                text(
                    "update workbench_tasks set pack_source='formal-test',pack_snapshot='{}',pack_digest=repeat('f',64) where id=:id"
                ),
                {"id": task["task_id"]},
            )
            other, _ = await add(repo, sid)
        assert not any(
            e["type"] == "interaction/opened"
            for e in await repo.list_events(session_id=sid)
        )
        page = await ExpertDesk(repo).waiting_page(owner_actor_id=OWNER)
        assert page["total"] == 1
        assert page["interactions"][0]["interaction_id"] == other
        with pytest.raises(NotFound):
            await repo.get_interaction(iid, owner_actor_id=OWNER)


async def test_history_and_reconnect_use_the_same_scoped_revision(db):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        initial = await repo.browser_event_scope(sid, owner_actor_id=OWNER)
        with pytest.raises(NotFound):
            await repo.browser_event_scope(sid, owner_actor_id=OTHER)
        async with repo.transaction():
            for _ in range(2):
                iid, token = await add(repo, sid)
                await repo.append_event(
                    session_id=sid,
                    kind="interaction",
                    event_type="interaction/opened",
                    payload={"interaction_id": iid, "token": token},
                )
        assert initial == await repo.browser_event_scope(sid, owner_actor_id=OWNER)
        async with db() as other:
            await other.execute(
                text(
                    "update workbench_interactions set audience='service' where id=:id"
                ),
                {"id": iid},
            )
            await other.commit()
        changed = await repo.browser_event_scope(sid, owner_actor_id=OWNER)
        assert initial != changed and len(changed) == 64
        after = await repo.list_events(session_id=sid)
        (visible,) = [e for e in after if e["type"] == "interaction/opened"]
        assert visible["payload"]["interaction_id"] != iid
        assert token not in str(after)


async def test_elapsed_deadline_invalidates_live_view_and_keeps_history_without_token(
    db,
):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        async with repo.transaction():
            iid, token = await add(
                repo, sid, expires=datetime.now(UTC) + timedelta(hours=1)
            )
            await repo.append_event(
                session_id=sid,
                kind="interaction",
                event_type="interaction/opened",
                payload={"interaction_id": iid, "token": token},
            )
        initial = await repo.browser_event_scope(sid, owner_actor_id=OWNER)
        assert token in str(await repo.list_events(session_id=sid))
        async with db() as other:
            await other.execute(
                text(
                    "update workbench_interactions set expires_at=now()-interval '1 second' where id=:i"
                ),
                {"i": iid},
            )
            await other.commit()
        assert not await repo.list_interactions(session_id=sid)
        assert initial != await repo.browser_event_scope(sid, owner_actor_id=OWNER)
        after = await repo.list_events(session_id=sid)
        assert iid in str(after)
        assert token not in str(after)


async def test_visible_predecessors_cross_pages_without_disclosing_service_events(db):
    _, _, sid = await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        async with repo.transaction():
            before = await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/requested",
                payload={"request_id": "one"},
            )
            iid, token = await add(repo, sid)
            hidden = await repo.append_event(
                session_id=sid,
                kind="interaction",
                event_type="interaction/opened",
                payload={"interaction_id": iid, "token": token},
            )
            await s.execute(
                text(
                    "update workbench_interactions set audience='service' where id=:i"
                ),
                {"i": iid},
            )
            after = await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={"request_id": "one", "turn": {"id": "a"}},
            )
        events = await repo.list_events(session_id=sid)
        assert events[0]["previous_visible_cursor"] == 0 and token not in str(events)
        assert events[-1]["previous_visible_cursor"] == before["cursor"]
        assert events[-1]["cursor"] == after["cursor"] == before["cursor"] + 2
        for cursor in (before["cursor"], hidden["cursor"]):
            assert (
                await repo.list_events(session_id=sid, after_cursor=cursor, limit=1)
                == events[-1:]
            )
        internal = await WorkbenchRepository(s).list_events(session_id=sid)
        assert len(internal) == len(events) + 1 and not any(
            "previous_visible_cursor" in e for e in internal
        )
        async with repo.transaction():
            await s.execute(
                text("update workbench_interactions set audience='owner' where id=:i"),
                {"i": iid},
            )
        [last] = await repo.list_events(session_id=sid, after_cursor=hidden["cursor"])
        assert last["previous_visible_cursor"] == hidden["cursor"]
