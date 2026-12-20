"""A handler can only recheck the approvals explicitly reported for one attempt."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_connection_oauth_db import Provider
from test_runtime_issues_db import OWNER, call, setup
from test_workbench_ledger_db import db as db
from test_workbench_native_waits_db import ask, digest_for

from app.application.dto.runtime_issue import Claim, OriginalReport
from app.application.errors.exceptions import AppException
from app.application.workbench.interactions import answer_interaction
from app.application.workbench.ledger import Ledger
from app.application.workbench.resource_history import current_authority
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.capabilities import CapabilityReauthRequired
from app.domain.workbench.states import AttemptState, TaskState
from app.infrastructure.workbench import issue_evidence as evidence
from app.infrastructure.workbench import runtime_issues as desk
from app.infrastructure.workbench.repository import WorkbenchRepository

USER = UUID(OWNER)


async def prepared(db, monkeypatch):
    staff, peer, task, _ = await setup(db, monkeypatch)
    async with db() as session:
        repo = WorkbenchRepository(session)
        led = Ledger(repo)
        await led.transition(str(task), TaskState.VALIDATING)
        await led.transition(str(task), TaskState.QUEUED)
        attempt = (
            await led.open_attempt(
                str(task),
                human_role="not_required",
                ai_role=EXECUTOR,
                step_id="compare",
                step_version="1",
            )
        )["attempt_id"]
        await led.attempt_transition(attempt, AttemptState.RUNNING, turn_id="one-turn")
        first = await ask(led, str(task), attempt, "a")
    return staff, peer, task, attempt, first


async def counters(db):
    async with db() as s:
        return (
            await s.execute(
                text("""select
        (select count(*) from workbench_commands),(select count(*) from workbench_calls),
        (select count(*) from workbench_attempts),(select count(*) from workbench_budget_ledger),
        (select count(*) from workbench_interactions where status='consumed'),
        (select count(*) from workbench_session_events),(select count(*) from workbench_native_grants),
        (select sum(state_version) from workbench_tasks)""")
            )
        ).one()


async def report(db, staff, task, share):
    snapshot = await call(db, evidence.preview, USER, task, None)
    assert snapshot.execution.approvals[0].kind == "codex"
    assert snapshot.execution.approvals[0].decision == "pending"
    body = OriginalReport(
        category="decision",
        snapshot=snapshot.snapshot,
        operation_id=uuid4(),
        include_execution=share,
    )
    ack = await call(db, evidence.original_report, USER, task, None, body)
    await call(
        db, desk.assign, staff, ack.issue_id, Claim(operation_id=uuid4(), revision=1)
    )
    return ack.issue_id


@pytest.mark.parametrize("share", [True, False])
async def test_new_prompt_is_not_added_to_shared_scope_or_answered_by_inspection(
    db, monkeypatch, share
):
    staff, peer, task, attempt, first = await prepared(db, monkeypatch)
    issue = await report(db, staff, task, share)
    async with db() as session:
        repo = WorkbenchRepository(session)
        await ask(Ledger(repo), str(task), attempt, "b")
        await answer_interaction(
            repo,
            first["interaction_id"],
            token=first["token"],
            owner_actor_id=OWNER,
            subject_digest=digest_for("a"),
            response={"decision": "decline"},
        )
    before = await counters(db)
    for _ in range(2):
        data = await call(db, desk.inspect_issue, staff, issue)
        if share:
            [original] = data.execution.approvals
            [current] = data.approval_check.items
            assert original.decision == "pending" and current.decision == "declined"
            assert current.received_at is None and current.sent_at is None
            assert current.requested_at == original.requested_at
        else:
            assert data.execution is None and data.approval_check is None
        exposed = data.model_dump_json()
        for private in (
            first["token"],
            first["interaction_id"],
            digest_for("a"),
            "wc -l",
            "/p/",
            "one-turn",
            "approval_scope",
        ):
            assert private not in exposed
    with pytest.raises(AppException):
        await call(db, desk.inspect_issue, peer, issue)
    with pytest.raises(AppException):
        await call(db, desk.inspect_issue, staff, issue, current_assignment=uuid4())
    assert await counters(db) == before
    async with db.begin() as s:
        await s.execute(
            text(
                "update workbench_interactions set subject_digest='other' where id=:id"
            ),
            {"id": first["interaction_id"]},
        )
    changed = await call(db, desk.inspect_issue, staff, issue)
    assert changed.approval_check is None
    if share:
        assert changed.execution.approvals[0].decision == "pending"


async def test_native_reply_and_late_result_are_separate_from_owner_answer(
    db, monkeypatch
):
    from test_workbench_native_waits_db import prompt_for

    from app.domain.workbench.native_approval import COMMAND

    staff, _, task, _, first = await prepared(db, monkeypatch)
    issue = await report(db, staff, task, True)
    channel = str(uuid4())
    async with db() as session:
        repo = WorkbenchRepository(session)
        await answer_interaction(
            repo,
            first["interaction_id"],
            token=first["token"],
            owner_actor_id=OWNER,
            subject_digest=digest_for("a"),
            response={"decision": "decline"},
        )
    async with db.begin() as session:
        sid = str(
            await session.scalar(
                text("select session_id from workbench_tasks where id=:id"),
                {"id": task},
            )
        )
        repo = WorkbenchRepository(session)
        await repo.log_approval(
            session_id=sid,
            task_id=str(task),
            request_id="a",
            method=COMMAND,
            summary=prompt_for("a").subject,
            decision="decline",
            source="user",
            interaction_id=first["interaction_id"],
            channel_id=channel,
            rpc_id=42,
        )
        assert await repo.native_dispatch(channel, 42, "thread", "one-turn")
        assert await repo.native_reply_receipt(channel, 42, thread="thread")
        await repo.native_operation_result(
            channel, sid, "thread", "one-turn", "b", COMMAND, "completed"
        )
    data = await call(db, desk.inspect_issue, staff, issue)
    [current] = data.approval_check.items
    assert current.decision == "declined" and current.result == "unknown"
    assert current.started_at and current.sent_at and not current.received_at
    async with db.begin() as session:
        await WorkbenchRepository(session).native_operation_result(
            channel, sid, "thread", "one-turn", "a", COMMAND, "declined"
        )
    data = await call(db, desk.inspect_issue, staff, issue)
    [current] = data.approval_check.items
    assert current.result == "declined" and current.received_at >= current.sent_at
    assert data.execution.approvals[0].decision == "pending"


async def test_approved_business_read_withdrawal_keeps_late_receipt_separate(
    db, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from app.application.workbench.approved_dispatch import record_dispatch
    from app.domain.workbench.models import InteractionPrompt
    from app.domain.workbench.states import WaitingReason

    staff, _, task, attempt, _ = await prepared(db, monkeypatch)
    provider = Provider(db, monkeypatch)
    provider.issue_refresh = False
    account = await provider.connect()
    tid, cid, identity = str(task), str(uuid4()), "c" * 64
    prompt = InteractionPrompt(
        title="读取",
        question="允许读取材料？",
        subject={
            "approval_kind": "business",
            "threadId": "thread",
            "turnId": "one-turn",
            "capability_call_id": cid,
        },
        options=[
            {"value": "accept_read_scope", "label": "提前批准读取"},
            {"value": "decline", "label": "拒绝"},
        ],
    )
    async with db() as session:
        request = await Ledger(WorkbenchRepository(session)).open_interaction(
            tid,
            kind="tool_approval",
            attempt_id=attempt,
            waiting_reason=WaitingReason.APPROVAL,
            subject_digest=identity,
            prompt=prompt,
        )
    iid = request["interaction_id"]
    async with db.begin() as session:
        sid = str(
            await session.scalar(
                text("select session_id from workbench_tasks where id=:id"),
                {"id": task},
            )
        )
        intent = {
            "operation": {"resources": ["probe"]},
            "revision": account["revision"],
        }
        await WorkbenchRepository(session).add_call(
            dict(
                id=cid,
                owner_actor_id=OWNER,
                session_id=sid,
                task_id=tid,
                attempt_id=attempt,
                kind="tool",
                origin="managed",
                call_key=cid,
                source_asset_id=account["id"],
                interaction_id=iid,
                digest=identity,
                status="awaiting_approval",
                detail=intent,
            )
        )
    issue = await report(db, staff, task, True)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.grant_call_read_scope(
                OWNER, cid, "one", datetime.now(UTC) + timedelta(minutes=3)
            )
            await Ledger(repo).respond_interaction(
                iid,
                token=request["token"],
                subject_digest=identity,
                owner_actor_id=OWNER,
                response={"decision": "accept", "remember_read": True},
            )
            await repo.update_call(OWNER, cid, "pending_dispatch", intent)
    async with db.begin() as session:
        repo = WorkbenchRepository(session)
        grant = await repo.capability_call(OWNER, cid)
        await record_dispatch(repo, OWNER, grant, "dispatching")
    provider.expire()
    with pytest.raises(CapabilityReauthRequired):
        await provider.lease(account)
    stale = await call(db, desk.inspect_issue, staff, issue)
    assert stale.approval_check.items[1].access == "changed"
    assert all(
        k not in stale.model_dump_json()
        for k in (account["id"], "external-one", "reauth_required")
    )
    async with db.begin() as session:
        repo = WorkbenchRepository(session)
        assert await repo.withdraw_read_approval(OWNER, grant, uuid4())
        await repo.update_call(OWNER, cid, "unknown", intent)
        usage = await repo.usage_evidence(OWNER, cid)
        assert await current_authority(repo, OWNER, usage) == "withdrawn"
    before = await counters(db)
    inspection = await call(db, desk.inspect_issue, staff, issue)
    native, business = inspection.approval_check.items
    assert native.kind == "codex" and native.decision == "pending"
    assert business.kind == "business" and business.decision == "approved"
    assert (
        business.access == "withdrawn" and business.withdrawn_at >= business.started_at
    )
    assert (
        business.result == "unknown"
        and business.sent_at is None
        and not business.received_at
    )
    assert before == await counters(db)
    async with db.begin() as session:
        repo = WorkbenchRepository(session)
        await repo.update_call(OWNER, cid, "succeeded", intent)
        await repo.append_event(
            session_id=sid,
            task_id=tid,
            attempt_id=attempt,
            kind="tool",
            event_type="capability/action_completed",
            payload={"call_id": cid, "status": "succeeded"},
        )
    inspection = await call(db, desk.inspect_issue, staff, issue)
    original = inspection.execution.approvals[1]
    assert original.result == "waiting" and original.decision == "pending"
    current = inspection.approval_check.items[1]
    assert (
        current.result == "completed" and current.received_at >= business.withdrawn_at
    )
    assert current.access == "withdrawn" and current.sent_at is None
    assert all(
        key not in inspection.model_dump_json()
        for key in [cid, iid, identity, "probe", "read_scope_key"]
    )
