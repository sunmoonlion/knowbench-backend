"""A service referral reuses the exact issue and never runs the underlying task."""

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_runtime_issues_db import OWNER, call, setup
from test_workbench_ledger_db import db as db

from app.application.dto.runtime_issue import (
    Claim,
    Disposition,
    Handover,
    OriginalReport,
)
from app.application.dto.service_handoff import (
    EvidenceReply,
    Referral,
    ScopedRequest,
    proof,
)
from app.application.dto.shared_preferences import identity_digest
from app.application.dto.visit_snapshot import Visitor
from app.application.errors.exceptions import AppException
from app.infrastructure.repositories import visit_position
from app.infrastructure.repositories.visit_position import check_followup
from app.infrastructure.security.relation_auth import relation_bindings
from app.infrastructure.workbench import issue_evidence as evidence
from app.infrastructure.workbench import runtime_issues as issues
from app.infrastructure.workbench.service_handoffs import read, receive, respond, stop

USER = Visitor(UUID(OWNER), "https://example.test", OWNER)


async def request(db, kind, key):
    async with db() as s:
        link = await check_followup(USER, kind, key, db=s)
    return Referral(
        source="knowservice",
        ticket=uuid4(),
        work=uuid4(),
        revision=1,
        link=link,
        category="decision",
        question="请查原状态",
        owner_digest=identity_digest(USER.issuer, USER.subject),
    )


async def send(db, r):
    async with db.begin() as s:
        return await receive(s, r)


async def test_report_returns_only_to_bound_owner_session_and_task_revision(
    db, monkeypatch
):
    monkeypatch.setattr(
        visit_position, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    _, _, task, _ = await setup(db, monkeypatch)
    received = await send(db, await request(db, "task", task))
    assert received.issue
    response = await call(db, evidence.progress, USER.actor_id, received.issue)
    origin = response.origin
    assert (
        origin
        and origin.task_id == origin.commission_id == task
        and origin.step is None
    )
    page = f"workbench/projects/{origin.project_id}/c/{origin.session_id}"
    fields = {"commission": str(task), "report": str(received.issue)}
    report = {"report": str(received.issue)}
    home = await visit_position.inspect_position(USER, "workbench", report)
    assert not home.item and home.revision == str(response.revision)
    for invalid in ({"report": str(uuid4())}, dict(report, ref=str(task))):
        with pytest.raises(AppException):
            await visit_position.inspect_position(USER, "workbench", invalid)
    bound = await visit_position.inspect_position(USER, page, fields)
    assert bound == await visit_position.linked_position(USER, "task", task)
    with pytest.raises(AppException):
        await call(db, evidence.progress, uuid4(), received.issue)
    async with db.begin() as s:
        await s.execute(
            text(
                "UPDATE workbench_tasks SET state_version=state_version+1 WHERE id=:id"
            ),
            dict(id=task),
        )
    with pytest.raises(AppException):
        await visit_position.inspect_position(USER, page, fields)
    assert (
        await call(db, evidence.progress, USER.actor_id, received.issue)
    ).origin == origin


async def test_one_issue_per_original_and_no_new_action(db, monkeypatch):
    op, _, task, _ = await setup(db, monkeypatch)
    req = await request(db, "task", task)
    current = await call(db, evidence.preview, USER.actor_id, task, None)
    source = await call(
        db,
        evidence.original_report,
        USER.actor_id,
        task,
        None,
        OriginalReport(
            operation_id=uuid4(),
            snapshot=current.snapshot,
            category=req.category,
            explanation="保留原说明",
        ),
    )
    left, right = await asyncio.gather(send(db, req), send(db, req))
    assert left == right and left.issue == source.issue_id and left.start == 2
    assert left == await call(db, read, req.work, 1, 0)
    for change in [dict(question="换内容"), dict(revision=2), dict(ticket=uuid4())]:
        with pytest.raises(AppException):
            await send(db, req.model_copy(update=change))
    with pytest.raises(ValidationError):
        Referral.model_validate(req.model_dump() | {"question": "secret=abc"})
    await call(
        db, issues.assign, op, left.issue, Claim(operation_id=uuid4(), revision=2)
    )
    data = await call(db, issues.inspect_issue, op, left.issue)
    assert data.service.key == task and not data.service.can_decline
    assert data.explanations == ["保留原说明", "请查原状态"]
    cmd = Disposition(
        operation_id=uuid4(),
        assignment_id=data.assignment_id,
        revision=3,
        basis_revision=2,
        action="decline",
        message="已核对",
        next_step="回原委托",
    )
    with pytest.raises(AppException):
        await call(db, evidence.disposition, op, left.issue, cmd)
    await call(
        db,
        evidence.disposition,
        op,
        left.issue,
        cmd.model_copy(update={"action": "close", "operation_id": uuid4()}),
    )
    result = await call(db, read, req.work, 1, 0)
    assert [e.action for e in result.events] == ["tracked", "close"]
    assert result.current == 4 and result.events[-1].message == "已核对"
    assert (
        "保留原说明" not in result.model_dump_json()
        and str(op.actor_id) not in result.model_dump_json()
    )
    assert (await call(db, read, req.work, 1, 3)).events == result.events[-1:]
    assert (await send(db, req.model_copy(update={"work": uuid4()}))).refusal == "ended"
    assert (await request(db, "task", task)).link == req.link
    async with db() as s:
        assert await s.scalar(text("select count(*) from runtime_issue_source")) == 2
        assert await s.scalar(text("select count(*) from runtime_issue")) == 1


async def test_project_refusal_and_revocation(db, monkeypatch):
    op, _, task, _ = await setup(db, monkeypatch)
    async with db() as s:
        project = await s.scalar(
            text("select project_id from workbench_tasks where id=:task"),
            dict(task=task),
        )
    req = await request(db, "project", project)
    denied = req.model_copy(update={"owner_digest": "0" * 64})
    assert (await send(db, denied)).refusal == "changed"
    assert (await send(db, denied)).issue is None
    req = req.model_copy(update={"revision": 2})
    ok = await send(db, req)
    assert ok.issue and ok.start == 1
    await call(db, issues.assign, op, ok.issue, Claim(operation_id=uuid4(), revision=1))
    data = await call(db, issues.inspect_issue, op, ok.issue)
    assert (
        data.service.key == project
        and data.service.can_decline
        and not data.continuation
    )
    cmd = Disposition(
        operation_id=uuid4(),
        assignment_id=data.assignment_id,
        revision=2,
        basis_revision=1,
        action="decline",
        message="需定位到实际委托",
        next_step="请补充步骤",
    )
    await call(db, evidence.disposition, op, ok.issue, cmd)
    assert (await call(db, read, req.work, 2, 2)).events[0].action == "decline"
    with pytest.raises(AppException):
        await send(db, req.model_copy(update={"revision": 3}))
    fixed = req.model_copy(update={"revision": 3, "question": "请按新的事项说明查步骤"})
    corrected = await send(db, fixed)
    assert corrected.issue == ok.issue and corrected.start == 4 and not corrected.events
    with pytest.raises(AppException):
        await call(db, issues.inspect_issue, op, ok.issue)
    await call(db, issues.assign, op, ok.issue, Claim(operation_id=uuid4(), revision=4))
    assert (await call(db, issues.inspect_issue, op, ok.issue)).service.can_decline
    original = await call(db, read, req.work, 2, 0)
    assert original.current == 3 and original.events[-1].action == "decline"
    assert len((await call(db, read, req.work, 3, 0)).events) == 1
    async with db.begin() as s:
        await s.execute(
            text("update workbench_projects set archived_at=now() where id=:key"),
            dict(key=project),
        )
    with pytest.raises(AppException):
        await call(db, issues.inspect_issue, op, ok.issue)
    assert (
        await send(db, req.model_copy(update={"work": uuid4(), "revision": 1}))
    ).refusal == "changed"


def test_handoff_only_from_service():
    p = "SERVICE_AUTH_SERVICE_HANDOFF_"
    env = {p + "CALLERS": "knowservice,knowmart"}
    for caller in ("KNOWSERVICE", "KNOWMART"):
        env.update(
            {
                p + caller + "_" + k: v
                for k, v in dict(
                    AUDIENCE="example",
                    SUBJECT_ALLOWLIST="sender",
                    REQUIRED_SCOPE="knowbench:service-handoff",
                ).items()
            }
        )
    assert [x.caller for x in relation_bindings("service-handoff", env)] == [
        "knowservice"
    ]


@pytest.mark.parametrize("mode", ["answer", "release", "withdraw", "unavailable"])
async def test_original_ticket_answers_only_its_own_live_request(db, monkeypatch, mode):
    staff, other, task, _ = await setup(db, monkeypatch)
    req = await request(db, "task", task)
    receipt = await send(db, req)
    key = receipt.issue
    await call(db, issues.assign, staff, key, Claim(operation_id=uuid4(), revision=1))
    current = await call(db, issues.inspect_issue, staff, key)
    ask = Disposition(
        operation_id=uuid4(),
        assignment_id=current.assignment_id,
        revision=2,
        basis_revision=1,
        action="ask",
        message="需说明入口",
        next_step="仅核对入口",
    )
    await call(db, evidence.disposition, staff, key, ask)
    pending = (await call(db, read, req.work, 1, 2)).events[0].evidence
    assert key and other.actor_id
    body = EvidenceReply(
        **req.address().model_dump(),
        issue=key,
        owner_digest=req.owner_digest,
        digest=receipt.digest,
        operation=uuid4(),
        observed=3,
        evidence=pending,
        message="本人给经办的答复",
        unavailable=mode == "unavailable",
    )

    async def post(**change):
        async with db.begin() as s:
            return await respond(s, body.model_copy(update=change))

    for change in (
        dict(work=uuid4()),
        dict(ticket=uuid4()),
        dict(owner_digest="0" * 64),
        dict(digest="0" * 64),
        dict(issue=uuid4()),
        dict(evidence=uuid4()),
        dict(observed=2),
    ):
        with pytest.raises(AppException):
            await post(**change)
    if mode in ("answer", "unavailable"):
        left, right = await asyncio.gather(post(), post())
        assert left == right and left.current == 4
        event = left.events[-1]
        assert event.action == "answered" and event.evidence == pending
        assert event.confirmation == proof(req.work, pending, body.operation)
        assert body.message not in left.model_dump_json()
        assert str(body.operation) not in left.model_dump_json()
        view = await call(db, issues.inspect_issue, staff, key)
        assert view.feedback[-1].unavailable == body.unavailable
        assert view.feedback[-1].message == body.message
        with pytest.raises(AppException):
            await post(message="同号更改")
    if mode == "withdraw":
        await call(
            db,
            evidence.disposition,
            staff,
            key,
            ask.model_copy(
                update=dict(
                    operation_id=uuid4(),
                    action="withdraw",
                    revision=3,
                    evidence_id=pending,
                )
            ),
        )
    else:
        await call(
            db,
            issues.assign,
            staff,
            key,
            Handover(
                operation_id=uuid4(),
                revision=3 if mode == "release" else 4,
                assignment_id=current.assignment_id,
                target=other.actor_id,
                reason="shift",
            ),
            target=other,
        )
        new = await call(db, issues.inspect_issue, other, key)
        assert not new.pending and body.message not in new.model_dump_json()
    with pytest.raises(AppException):
        await post(operation=uuid4())
    progress = await call(db, read, req.work, 1, 3)
    assert progress.events[-1].action == {
        "withdraw": "withdraw",
        "release": "released",
    }.get(mode, "tracked")
    assert body.message not in progress.model_dump_json()


@pytest.mark.parametrize("mode", ["single", "shared", "decided", "race", "pending"])
async def test_stop_only_its_own_open_referral(db, monkeypatch, mode):
    staff, _, task, _ = await setup(db, monkeypatch)
    req = await request(db, "task", task)
    referral = await send(db, req)
    key = referral.issue
    assert key
    body = ScopedRequest(
        **req.address().model_dump(),
        owner_digest=req.owner_digest,
        operation=uuid4(),
        observed=1,
        digest=req.digest(),
        issue=key,
    )

    async def post(**updates):
        async with db.begin() as s:
            return await stop(s, body.model_copy(update=updates))

    for change in [
        dict(ticket=uuid4()),
        dict(digest="0" * 64),
        dict(owner_digest="0" * 64),
        dict(observed=99),
    ]:
        with pytest.raises(AppException):
            await post(**change)
    if mode == "shared":
        assert (
            await send(db, req.model_copy(update=dict(ticket=uuid4(), work=uuid4())))
        ).issue == key
    if mode in ("decided", "race", "pending"):
        await call(
            db, issues.assign, staff, key, Claim(operation_id=uuid4(), revision=1)
        )
        item = await call(db, issues.inspect_issue, staff, key)
        close = Disposition(
            assignment_id=item.assignment_id,
            operation_id=uuid4(),
            revision=2,
            action="ask" if mode == "pending" else "close",
            basis_revision=1,
            message="原结果",
            next_step="原入口",
        )
        if mode == "race":
            result = await asyncio.gather(
                post(),
                call(db, evidence.disposition, staff, key, close),
                return_exceptions=True,
            )
            assert not isinstance(result[0], BaseException)
        else:
            await call(db, evidence.disposition, staff, key, close)
    first, repeated = await asyncio.gather(post(), post())
    assert first == repeated == await call(db, read, req.work, 1, 1)
    assert first.stop and first.stop.operation == body.operation
    if mode != "race":
        assert first.stop.outcome == dict(shared="shared", decided="decided").get(
            mode, "stopped"
        )
    if mode == "shared":
        assert (
            await call(
                db, issues.assign, staff, key, Claim(operation_id=uuid4(), revision=2)
            )
        ).revision == 3
    else:
        assert first.events[-1].action == (
            "cancel" if first.stop.outcome == "stopped" else "close"
        )
        assert sum(e.action in ("cancel", "close") for e in first.events) == 1
        assert not (await call(db, evidence.progress, USER.actor_id, key)).pending
    with pytest.raises(AppException):
        await post(operation=uuid4())
    assert (await request(db, "task", task)).link == req.link
