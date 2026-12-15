"""Exercise actual assignments and concurrent revisions on PostgreSQL."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER, Ledger, WorkbenchRepository, handover, seed
from test_workbench_ledger_db import db as db

from app.application.dto.relationship import ConflictReceipt
from app.application.dto.runtime_issue import Claim, Handover, OriginalReport, Report
from app.application.errors.exceptions import AppException
from app.domain.security import Principal
from app.infrastructure.workbench import issue_evidence as evidence
from app.infrastructure.workbench import runtime_issues as issues


def operator():
    now = datetime.now(UTC)
    return Principal(
        actor_type="user",
        subject=str(uuid4()),
        issuer="https://example.test",
        app="knowbench",
        surface="admin",
        roles=(issues.ROLE,),
        audience="staff",
        actor_id=uuid4(),
        expires_at=now + timedelta(hours=1),
        authenticated_at=now,
        session_epoch=1,
        policy_version="v1",
    )


async def setup(factory, monkeypatch):
    a, b = operator(), operator()
    verdicts = {}

    async def verify(check):
        return ConflictReceipt(
            check_id=uuid4(),
            revision=7,
            checked_at=datetime.now(UTC),
            result=verdicts.get(check.candidate.subject, "different"),
        )

    monkeypatch.setattr(issues, "verify_relationship", verify)
    async with factory.begin() as s:
        for who in (a, b, None):
            await s.execute(
                text("""
                INSERT INTO auth_user(id,issuer,subject,organization,surface,active)
                VALUES (:id,'https://example.test',:subject,:org,:surface,true)
            """),
                dict(
                    id=who.actor_id if who else UUID(OWNER),
                    subject=who.subject if who else OWNER,
                    org="sunmoon-staff" if who else "sunmoonai",
                    surface="admin" if who else "web",
                ),
            )
    _, _, sid = await seed(factory, kind="expert")
    async with factory() as s:
        row = await Ledger(WorkbenchRepository(s)).handover(
            handover(sid), owner_actor_id=OWNER
        )
        task = UUID(row["task_id"])
    return a, b, task, verdicts


async def call(factory, method, *args, **kw):
    async with factory() as s:
        return await method(s, *args, **kw)


async def test_runtime_assignment_race_and_replay(db, monkeypatch):
    a, b, task, verdicts = await setup(db, monkeypatch)
    source = await call(db, evidence.preview, UUID(OWNER), task, None)
    report = OriginalReport(
        operation_id=uuid4(), snapshot=source.snapshot, category="progress"
    )

    async def submit(r):
        return await call(db, evidence.original_report, UUID(OWNER), task, None, r)

    left, right, third = await asyncio.gather(
        submit(report),
        submit(report),
        submit(report.model_copy(update={"operation_id": uuid4()})),
    )
    assert left == right == third
    with pytest.raises(AppException, match="cursor"):
        await submit(report.model_copy(update={"category": "decision"}))
    with pytest.raises(AppException):
        await call(db, evidence.original_report, uuid4(), task, None, report)
    issue = left.issue_id

    async def inspect(who):
        return await call(db, issues.inspect_issue, who, issue)

    async def assign(who, r, **kw):
        return await call(db, issues.assign, who, issue, r, **kw)

    with pytest.raises(AppException):
        await inspect(a)
    one, two = [Claim(operation_id=uuid4(), revision=1) for _ in range(2)]
    for verdict in ("same", "unknown"):
        verdicts[a.subject] = verdict
        with pytest.raises(AppException) as e:
            await assign(a, one)
        assert e.value.code == "independent_review_required"
    verdicts.clear()
    wins = await asyncio.gather(assign(a, one), assign(b, two), return_exceptions=True)
    assert sum(isinstance(x, AppException) for x in wins) == 1, wins
    if isinstance(wins[0], AppException):
        a, b, one, two = b, a, two, one
    assert (await assign(a, one)).revision == 2
    with pytest.raises(AppException):
        await inspect(b)
    data = await inspect(a)
    assert data.task_id == task and "年报" not in data.model_dump_json()
    request = Handover(
        operation_id=uuid4(),
        target=b.actor_id,
        assignment_id=data.assignment_id,
        revision=2,
        reason="shift",
    )
    verdicts[b.subject] = "same"
    with pytest.raises(AppException):
        await assign(a, request, target=b)
    assert (await inspect(a)).summary.revision == 2
    verdicts.clear()
    assert (await assign(a, request, target=b)).revision == 3
    with pytest.raises(AppException):
        await assign(a, request, target=b)
    with pytest.raises(AppException):
        await inspect(a)
    assert len((await inspect(b)).history) == 3
    await call(db, issues.release, b.actor_id)
    with pytest.raises(AppException):
        await inspect(b)
    with pytest.raises(AppException):
        await assign(a, one)
    async with db() as s:
        assert await s.scalar(text("SELECT count(*) FROM runtime_issue_notice")) == 4
        assert await s.scalar(text("SELECT count(*) FROM runtime_issue_source")) == 2
        assert await s.scalar(text("SELECT state_version FROM workbench_tasks")) == 0


async def test_queue_filters_before_paging_expiry_and_changed_identity(db, monkeypatch):
    a, b, task, verdicts = await setup(db, monkeypatch)
    source = await call(db, evidence.preview, UUID(OWNER), task, None)
    for category in ("progress", "decision", "receipt"):
        await call(
            db,
            evidence.original_report,
            UUID(OWNER),
            task,
            None,
            OriginalReport(
                operation_id=uuid4(), snapshot=source.snapshot, category=category
            ),
        )

    async def page(cursor=None, queue="available", who=a):
        return await call(
            db,
            issues.queue_page,
            who,
            queue,
            category=None,
            issue_id=None,
            since=None,
            cursor=cursor,
            limit=1,
        )

    async with db.begin() as s:
        await s.execute(
            text("UPDATE runtime_issue SET due_at=now() WHERE category<>'receipt'")
        )
    p = await page()
    q = await page(p.cursor)
    r = await page(q.cursor)
    assert r.cursor is None and r.items[0].category == "receipt"
    assert p.items[0].issue_id < q.items[0].issue_id
    issue = p.items[0].issue_id
    await call(db, issues.assign, a, issue, Claim(operation_id=uuid4(), revision=1))
    assert not (await page(queue="mine", who=b)).items
    assert (await page(queue="mine")).items[0].issue_id == issue
    verdicts[a.subject] = "same"
    with pytest.raises(AppException):
        await call(db, issues.inspect_issue, a, issue)
    assert (await page()).items[0].revision == 3
    await call(db, issues.assign, b, issue, Claim(operation_id=uuid4(), revision=3))
    async with db.begin() as s:
        await s.execute(
            text("UPDATE runtime_issue SET assigned_until=now() WHERE id=:id"),
            {"id": issue},
        )
    with pytest.raises(AppException):
        await call(db, issues.inspect_issue, b, issue)
    assert (await page()).items[0].revision == 5


async def test_retired_expert_report_is_receipt_only(db, monkeypatch):
    _, _, task, _ = await setup(db, monkeypatch)
    owner = UUID(OWNER)
    original = Report(operation_id=uuid4(), task_revision=0, category="progress")
    key = uuid4()
    async with db.begin() as s:
        await s.execute(
            text("""
            INSERT INTO runtime_issue(id,owner_id,task_id,task_revision,category,attempt_id,step_index,observed_state,observed_at)
            SELECT :id,:owner,id,state_version,'progress',active_attempt_id,current_step,state,updated_at
            FROM workbench_tasks WHERE id=:task AND owner_actor_id=:owner
        """),
            dict(id=key, owner=owner, task=task),
        )
        await s.execute(
            text("""
            INSERT INTO runtime_issue_source(source,actor_id,operation_id,issue_id)
            VALUES('workbench',:owner,:op,:issue)
        """),
            dict(owner=owner, op=original.operation_id, issue=key),
        )

    async def replay(body):
        return await call(db, issues.legacy_receipt, owner, task, body)

    assert (await replay(original)).issue_id == key
    assert (await call(db, issues.reports, owner, task)).items == [
        await replay(original)
    ]
    for change in (
        dict(category="receipt"),
        dict(operation_id=uuid4()),
        dict(task_revision=1),
    ):
        with pytest.raises(AppException):
            await replay(original.model_copy(update=change))
    async with db() as s:
        assert await s.scalar(text("SELECT count(*) FROM runtime_issue_source")) == 1
        assert await s.scalar(text("SELECT count(*) FROM runtime_issue_event")) == 0
