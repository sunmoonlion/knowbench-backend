"""Issue evidence uses a frozen original reference and explicit assignment consent."""

import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_runtime_issues_db import OWNER, call, setup
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed

from app.application.dto.runtime_issue import (
    Claim,
    Disposition,
    Handover,
    OriginalReport,
    Reply,
)
from app.application.errors.exceptions import AppException
from app.application.workbench.session_service import SessionService
from app.infrastructure.workbench import issue_evidence as evidence
from app.infrastructure.workbench import runtime_issues as desk
from app.infrastructure.workbench.repository import WorkbenchRepository

USER = UUID(OWNER)


async def start(db, monkeypatch, origin):
    a, b, task, verdicts = await setup(db, monkeypatch)
    async with db() as s:
        baseline = await s.scalar(
            text(
                "SELECT jsonb_agg(to_jsonb(l) ORDER BY to_jsonb(l)::text) FROM workbench_budget_ledger l"
            )
        )
        assert len(baseline) == 1
    req = None
    if origin != "task":
        task = None
        req = uuid4()
        if origin == "accepted":
            _, _, sid = await seed(db, root="/home/u/research/another")
            async with db() as s:
                await SessionService(WorkbenchRepository(s)).accept_user_turn(
                    sid, OWNER, "NEVER DISCLOSE PROMPT", str(req)
                )
    snapshot = await call(db, evidence.preview, USER, task, req)
    assert not snapshot.items
    body = OriginalReport(
        category="progress",
        snapshot=snapshot.snapshot,
        operation_id=uuid4(),
        explanation="原问题没有显示进度",
    )

    async def submit(r):
        return await call(db, evidence.original_report, USER, task, req, r)

    one, two = await asyncio.gather(submit(body), submit(body))
    assert one == two == await call(db, evidence.find_report, USER, body.operation_id)
    with pytest.raises(AppException):
        await submit(body.model_copy(update={"category": "receipt"}))
    with pytest.raises(AppException):
        await call(db, evidence.find_report, uuid4(), body.operation_id)
    await call(
        db, desk.assign, a, one.issue_id, Claim(operation_id=uuid4(), revision=1)
    )
    facts = await call(db, desk.inspect_issue, a, one.issue_id)
    assert "NEVER DISCLOSE" not in facts.model_dump_json()
    assert (
        facts.task_id == task
        and facts.turn_request_id == req
        and facts.summary.revision == 2
    )
    if origin == "accepted":
        assert facts.facts["message"] == "yes" and facts.facts["dispatch"] == "ready"
    if origin == "unconfirmed":
        assert not facts.source_session and not facts.facts
    return a, b, one.issue_id, facts, verdicts, baseline


def action(view, kind, **kwargs):
    return Disposition(
        assignment_id=view.assignment_id,
        action=kind,
        operation_id=uuid4(),
        revision=view.summary.revision,
        basis_revision=1,
        message="请核对原步骤状态，用于查证回执",
        next_step="核对后回告",
        **kwargs,
    )


@pytest.mark.parametrize("origin", ["task", "accepted", "unconfirmed"])
async def test_evidence_is_scoped_to_receiving_assignment(db, monkeypatch, origin):
    a, b, key, view, verdicts, baseline = await start(db, monkeypatch, origin)

    async def inspect(staff):
        return await call(db, desk.inspect_issue, staff, key)

    async def decide(staff, body):
        return await call(db, evidence.disposition, staff, key, body)

    async def reply(body):
        return await call(db, evidence.reply, USER, key, body)

    ask = action(view, "ask", piece="status")
    verdicts[a.subject] = "unknown"
    with pytest.raises(AppException):
        await decide(a, ask)
    verdicts.clear()
    r = await decide(a, ask)
    assert r == await decide(a, ask)
    owner = await call(db, evidence.progress, USER, key)
    assert (await call(db, evidence.my_reports, USER, None)).items[0].issue_id == key
    assert not (await call(db, evidence.my_reports, uuid4(), None)).items
    assert bool(owner.origin) == (origin != "unconfirmed")
    assert owner.pending and set(owner.preview) == {"status", "observed_at"}
    response = Reply(
        operation_id=uuid4(),
        revision=owner.revision,
        evidence_id=owner.pending,
        piece="status",
        message="只给当次经办人",
    )
    with pytest.raises(AppException):
        await reply(response.model_copy(update={"piece": "receipt"}))
    with pytest.raises(AppException):
        await call(db, evidence.reply, uuid4(), key, response)
    left, right = await asyncio.gather(reply(response), reply(response))
    assert left == right and left.revision == 4
    with pytest.raises(AppException):
        await reply(response.model_copy(update={"message": "不同内容"}))
    received = await inspect(a)
    assert received.feedback[-1].fragment == owner.preview
    hand = Handover(
        operation_id=uuid4(),
        revision=4,
        assignment_id=view.assignment_id,
        target=b.actor_id,
        reason="shift",
    )
    await call(db, desk.assign, a, key, hand, target=b)
    with pytest.raises(AppException):
        await inspect(a)
    with pytest.raises(AppException):
        await decide(a, action(received, "finding"))
    after = await inspect(b)
    assert "只给当次经办人" not in after.model_dump_json()
    hidden = after.feedback[-1]
    assert hidden.restricted and not hidden.message and hidden.fragment is None
    close = action(after, "close")
    assert (await decide(b, close)).revision == 6
    assert (await decide(b, close)).revision == 6
    assert (await call(db, evidence.progress, USER, key)).closed
    assert await reply(response) == left
    with pytest.raises(AppException):
        await reply(
            response.model_copy(update={"operation_id": uuid4(), "revision": 6})
        )
    async with db() as s:
        assert await s.scalar(text("SELECT count(*) FROM runtime_issue_notice")) == 6
        assert await s.scalar(text("SELECT count(*) FROM runtime_issue_source")) == 1
        assert await s.scalar(text("SELECT state_version FROM workbench_tasks")) == 0
        assert await s.scalar(text("SELECT count(*) FROM workbench_commands")) == int(
            origin == "accepted"
        )
        assert (
            await s.scalar(
                text(
                    "SELECT jsonb_agg(to_jsonb(l) ORDER BY to_jsonb(l)::text) FROM workbench_budget_ledger l"
                )
            )
            == baseline
        )


@pytest.mark.parametrize(
    "mode", ["withdraw", "handover", "revoked", "unavailable", "lost"]
)
async def test_supplement_will_not_follow_a_changed_recipient(db, monkeypatch, mode):
    a, b, key, view, _, _ = await start(db, monkeypatch, "task")
    await call(db, evidence.disposition, a, key, action(view, "ask", piece="receipt"))
    pending = await call(db, desk.inspect_issue, a, key)
    assert pending.pending
    reply = Reply(
        operation_id=uuid4(),
        revision=3,
        evidence_id=pending.pending,
        message="目前无法提供",
        unavailable=True,
    )
    with pytest.raises(AppException):
        await call(db, evidence.disposition, a, key, action(pending, "close"))
    if mode == "withdraw":
        await call(
            db,
            evidence.disposition,
            a,
            key,
            action(pending, "withdraw", evidence_id=pending.pending),
        )
    elif mode == "handover":
        await call(
            db,
            desk.assign,
            a,
            key,
            Handover(
                operation_id=uuid4(),
                revision=3,
                assignment_id=pending.assignment_id,
                target=b.actor_id,
                reason="shift",
            ),
            target=b,
        )
    elif mode == "revoked":
        await call(db, desk.release, a.actor_id)
    elif mode == "unavailable":
        await call(db, evidence.reply, USER, key, reply)
        updated = await call(db, desk.inspect_issue, a, key)
        assert updated.feedback[-1].unavailable and not updated.feedback[-1].fragment
    else:
        async with db.begin() as s:
            await s.execute(
                text("UPDATE workbench_tasks SET owner_actor_id=:id"), dict(id=uuid4())
            )
    with pytest.raises(AppException):
        await call(
            db,
            evidence.reply,
            USER,
            key,
            reply.model_copy(update={"operation_id": uuid4()}),
        )
    last = await call(db, evidence.progress, USER, key)
    assert last.pending is None
    if mode == "lost":
        assert not last.available and not last.feedback


async def test_an_added_explanation_invalidates_a_stale_close(db, monkeypatch):
    a, _, key, view, _, _ = await start(db, monkeypatch, "task")
    snap = await call(db, evidence.preview, USER, view.task_id, None)
    report = OriginalReport(
        operation_id=uuid4(),
        category="progress",
        snapshot=snap.snapshot,
        explanation="另见第二步",
    )
    for _ in range(2):
        ack = await call(db, evidence.original_report, USER, view.task_id, None, report)
        assert ack.issue_id == key
    with pytest.raises(AppException):
        await call(db, evidence.disposition, a, key, action(view, "close"))
    current = await call(db, desk.inspect_issue, a, key)
    assert current.summary.revision == 3 and current.explanations == [
        "原问题没有显示进度",
        "另见第二步",
    ]
    async with db() as session, session.begin():
        await session.execute(
            text(
                "UPDATE workbench_sessions SET archived_at=clock_timestamp() WHERE id=(SELECT session_id FROM workbench_tasks WHERE id=:task)"
            ),
            dict(task=view.task_id),
        )
    with pytest.raises(AppException):
        await call(db, evidence.preview, USER, view.task_id, None)
    with pytest.raises(AppException):
        await call(db, desk.inspect_issue, a, key)
    assert not (await call(db, evidence.progress, USER, key)).available
