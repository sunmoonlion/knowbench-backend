"""Issue evidence uses a frozen original reference and explicit assignment consent."""

import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_file_versions_db import HUNK, NEW, OLD, PATCH
from test_runtime_issues_db import OWNER, call, setup
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from test_workbench_routes import make_client as make_client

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


async def test_explicit_issue_preview_is_frozen_minimal_and_never_implied_by_replay(
    db, monkeypatch
):
    a, b, _, _ = await setup(db, monkeypatch)
    req = uuid4()
    _, _, sid = await seed(db, root="/home/u/research/other")
    async with db() as s:
        repo = WorkbenchRepository(s)
        await SessionService(repo).accept_user_turn(
            sid, OWNER, "PRIVATE REQUEST", str(req)
        )
        async with repo.transaction():
            await repo.acquire_leases(runner_id="fixture", ttl_seconds=30)
            cmd = next(
                row
                for row in await repo.claim_commands(claimed_by="fixture")
                if row["session_id"] == sid
            )
            await repo.require_dispatch(cmd, begin=True)
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={
                    "command_id": cmd["id"],
                    "request_id": str(req),
                    "by": "user",
                    "agent_dispatch": cmd["payload"]["agent_dispatch"],
                    "turn": {"id": "fixture-turn"},
                    "thread_id": "fixture-thread",
                    "execution_tools": ["private-tool"],
                },
            )
    first = await call(db, evidence.preview, USER, None, req)
    assert (
        first.execution
        and first.execution.duty == "interactor"
        and first.execution.model == "unknown"
    )

    def report(snap, include, category="receipt"):
        return OriginalReport(
            category=category,
            snapshot=snap.snapshot,
            include_execution=include,
            operation_id=uuid4(),
        )

    async def submit(body):
        return await call(db, evidence.original_report, USER, None, req, body)

    async def inspect(key):
        await call(db, desk.assign, a, key, Claim(operation_id=uuid4(), revision=1))
        with pytest.raises(AppException):
            await call(db, desk.inspect_issue, b, key)
        return await call(db, desk.inspect_issue, a, key)

    plain = report(first, False, "progress")
    ack = await submit(plain)
    assert (await inspect(ack.issue_id)).execution is None
    with pytest.raises(AppException):
        await submit(plain.model_copy(update={"include_execution": True}))
    with pytest.raises(AppException):
        await submit(report(first, True, "progress"))
    body = report(first, True)
    ack = await submit(body)
    inspection = await inspect(ack.issue_id)
    assert inspection.execution == first.execution
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/started",
                payload={
                    "threadId": "fixture-thread",
                    "turn": {
                        "id": "fixture-turn",
                        "model": "private-model",
                        "modelProvider": "private-vendor",
                    },
                },
            )
    newer = await call(db, evidence.preview, USER, None, req)
    assert (
        newer.execution
        and newer.execution.model == "different"
        and newer.snapshot != first.snapshot
    )
    assert (await submit(body)).issue_id == ack.issue_id
    with pytest.raises(AppException):
        await submit(report(first, True, "decision"))
    frozen = await call(db, desk.inspect_issue, a, ack.issue_id)
    assert frozen.execution == first.execution
    for raw in (
        "PRIVATE REQUEST",
        "private-model",
        "private-tool",
        "private-vendor",
        "fixture-thread",
        "fixture-turn",
        "kimi-k3",
        "credential",
    ):
        assert raw not in frozen.model_dump_json() + newer.model_dump_json()


async def test_issue_preview_uses_only_active_attempt_and_excludes_model_names(
    db, monkeypatch
):
    from app.application.workbench.ledger import Ledger
    from app.domain.workbench.ai_roles import PLANNER
    from app.domain.workbench.states import TaskState

    _, _, task, _ = await setup(db, monkeypatch)
    initial = await call(db, evidence.preview, USER, task, None)
    assert initial.execution is None
    async with db() as s:
        ledger = Ledger(WorkbenchRepository(s))
        await ledger.transition(str(task), TaskState.VALIDATING)
        await ledger.transition(str(task), TaskState.QUEUED)
        await ledger.open_attempt(
            str(task),
            step_id="draft",
            step_version="1",
            human_role="not_required",
            ai_role=PLANNER,
        )
    snap = await call(db, evidence.preview, USER, task, None)
    assert snap.execution and snap.execution.duty == "planner"
    assert "kimi" not in snap.model_dump_json()


async def test_chosen_opening_report_never_substitutes_the_active_attempt(
    db, monkeypatch
):
    from app.application.workbench.ledger import Ledger
    from app.domain.workbench.ai_roles import EXECUTOR, PLANNER
    from app.domain.workbench.states import AttemptState, TaskState

    staff, peer, task, _ = await setup(db, monkeypatch)
    async with db() as session:
        repo = WorkbenchRepository(session)
        ledger = Ledger(repo)
        await ledger.transition(str(task), TaskState.VALIDATING)
        await ledger.transition(str(task), TaskState.QUEUED)
        first = await ledger.open_attempt(
            str(task),
            step_id="draft",
            step_version="1",
            human_role="not_required",
            ai_role=PLANNER,
        )
        await ledger.attempt_transition(first["attempt_id"], AttemptState.RUNNING)
        await ledger.attempt_transition(first["attempt_id"], AttemptState.COMPLETED)
        second = await ledger.open_attempt(
            str(task),
            step_id="next",
            step_version="1",
            human_role="not_required",
            ai_role=EXECUTOR,
        )
        original, active = await repo.list_task_events(
            str(task), types=("attempt/opened",)
        )
        event = UUID(str(original["id"]))
        other = UUID(str(active["id"]))
        [received] = await repo.list_task_events(str(task), types=("task/received",))

    async def preview(key):
        return await call(db, evidence.preview, USER, task, None, key)

    old = await preview(event)
    now = await preview(None)
    assert now.execution.duty == "executor" and not now.execution.selected
    assert old.execution.duty == "planner" and old.execution.selected.number == 1
    assert old.execution.selected.member == "original"
    assert (await preview(other)).execution.selected.number == 2
    assert str(event) not in old.model_dump_json()
    for wrong in (uuid4(), UUID(str(received["id"])), UUID(first["attempt_id"])):
        with pytest.raises(AppException):
            await preview(wrong)
    with pytest.raises(AppException):
        await call(db, evidence.preview, uuid4(), task, None, event)
    with pytest.raises(AppException):
        await call(db, evidence.preview, USER, None, uuid4(), event)

    async def submit(body, key=event):
        return await call(db, evidence.original_report, USER, task, None, body, key)

    body = OriginalReport(
        category="progress",
        snapshot=old.snapshot,
        operation_id=uuid4(),
        include_execution=True,
    )
    for mismatch in (other, None):
        with pytest.raises(AppException):
            await submit(body, mismatch)
    ack = await submit(body)
    assert (await submit(body)).issue_id == ack.issue_id
    with pytest.raises(AppException):
        await submit(body, other)
    with pytest.raises(AppException):
        await submit(
            body.model_copy(
                update={
                    "operation_id": uuid4(),
                    "snapshot": (await preview(other)).snapshot,
                }
            ),
            other,
        )
    await call(
        db, desk.assign, staff, ack.issue_id, Claim(operation_id=uuid4(), revision=1)
    )
    with pytest.raises(AppException):
        await call(db, desk.inspect_issue, peer, ack.issue_id)
    saved = await call(db, desk.inspect_issue, staff, ack.issue_id)
    assert saved.execution == old.execution
    assert (
        str(saved.attempt_id) == second["attempt_id"]
        and saved.continuation.state == "attempt"
    )
    assert (
        str(event) not in saved.model_dump_json()
        and first["attempt_id"] not in saved.model_dump_json()
    )
    plain = await submit(
        body.model_copy(
            update={
                "category": "decision",
                "operation_id": uuid4(),
                "include_execution": False,
            }
        )
    )
    await call(
        db, desk.assign, staff, plain.issue_id, Claim(operation_id=uuid4(), revision=1)
    )
    assert (await call(db, desk.inspect_issue, staff, plain.issue_id)).execution is None


@pytest.mark.parametrize("kind", ["accepted", "task"])
async def test_refresh_checks_only_bound_work_and_gives_no_restart_right(
    db, monkeypatch, kind
):
    from dataclasses import replace

    from app.application.workbench import collaboration_runtime as upper

    a, b, issue, first, _, ledger = await start(db, monkeypatch, kind)
    view = first.continuation
    assert view and view.definition == "original"
    assert view.state == ("queued" if kind == "accepted" else "pending")

    async def refresh(who=a):
        return await call(db, desk.inspect_issue, who, issue)

    with pytest.raises(AppException):
        await refresh(b)
    assert (
        await call(db, desk.inspect_issue, a, issue, first.assignment_id, "receipt")
    ).continuation is None
    old = upper.runtime.default
    newer = replace(old, version="2")
    monkeypatch.setattr(upper, "runtime", upper.CollaborationRuntime(newer))
    frozen = await refresh()
    assert (
        frozen.continuation.state == "version_hold"
        and frozen.continuation.definition == "unavailable"
    )
    assert frozen.facts == first.facts and frozen.observed_state == first.observed_state
    monkeypatch.setattr(
        upper, "runtime", upper.CollaborationRuntime(newer, retained=(old,))
    )
    assert (await refresh()).continuation.definition == "retained"
    monkeypatch.setattr(
        upper,
        "runtime",
        upper.CollaborationRuntime(replace(newer, compatible_from=frozenset({"1"}))),
    )
    compatible = await refresh()
    assert (
        compatible.continuation.definition == "compatible"
        and compatible.continuation.state == view.state
    )
    assert (
        compatible.execution is None
        and "NEVER DISCLOSE" not in compatible.model_dump_json()
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        if kind == "accepted":
            await SessionService(repo).interrupt_user_turn(
                str(first.source_session),
                OWNER,
                None,
                request_id=str(first.turn_request_id),
                operation_id=str(uuid4()),
            )
        else:
            async with repo.transaction():
                await s.execute(
                    text(
                        "UPDATE workbench_tasks SET state_version=state_version+1 WHERE id=:id"
                    ),
                    {"id": first.task_id},
                )
    after = await refresh()
    assert after.continuation.state == (
        "cancelled" if kind == "accepted" else "changed"
    )
    assert (
        after.facts == first.facts and after.summary.revision == first.summary.revision
    )
    async with db() as s:
        assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))
        assert not await s.scalar(
            text(
                "SELECT count(*) FROM workbench_commands WHERE dispatched_at IS NOT NULL"
            )
        )
        assert ledger == await s.scalar(
            text(
                "SELECT jsonb_agg(to_jsonb(l) ORDER BY to_jsonb(l)::text) FROM workbench_budget_ledger l"
            )
        )


@pytest.mark.parametrize("ack", [False, True])
async def test_bound_turn_claims_retain_requeues_and_refuse_late_results(
    db, monkeypatch, ack
):
    monkeypatch.setattr(desk, "_CLAIMS_PER_PAGE", 1)
    staff, other, key, first, _, _ = await start(db, monkeypatch, "accepted")
    assert first.continuation.claims.since_submission
    assert not first.continuation.claims.items
    command = first.facts["command_id"]
    runner = "private-runner"

    async def read(**kw):
        return await call(db, desk.inspect_issue, staff, key, **kw)

    async with db() as s:
        repo = WorkbenchRepository(s)

        async def claim():
            await repo.acquire_leases(runner_id=runner, ttl_seconds=30)
            rows = await repo.claim_commands(claimed_by=runner)
            return next(c for c in rows if c["id"] == command)

        async with repo.transaction():
            old = await claim()
        held = await read()
        assert held.continuation.claims.items[0].state == "claimed"
        async with repo.transaction():
            await repo.release_leases(runner_id=runner)
            assert await repo.requeue_stale_commands() == 1
        async with repo.transaction():
            fresh = await claim()
            assert old["lease_generation"] != fresh["lease_generation"]
            await repo.require_dispatch(fresh, begin=True)
            assert not await repo.finish_command(
                command,
                claimed_by=runner,
                lease_generation=old["lease_generation"],
                claimed_at=old["claimed_at"],
                error="late",
            )
        page = await read()
        view = page.continuation.claims
        assert view.before == 2 and view.acknowledgement == "unknown"
        (current,) = view.items
        assert current.ordinal == 2 and current.state == "dispatching"
        assert (
            current.changed_generation
            and current.dispatch_started_at
            and not current.closed_at
        )
        kwargs = dict(before_claim=2, current_assignment=first.assignment_id)
        with pytest.raises(AppException):
            await read(before_claim=2)
        with pytest.raises(AppException):
            await read(before_claim=2, current_assignment=uuid4())
        previous = (await read(**kwargs)).continuation.claims
        assert previous.before is None
        (former,) = previous.items
        assert (
            former.state == "requeued"
            and former.closed_at
            and not former.dispatch_started_at
        )
        assert former.changed_generation is None and former.ordinal == 1
        for private in (
            runner,
            *[str(fresh[k]) for k in ("sandbox_id", "lease_generation")],
            "NEVER DISCLOSE",
        ):
            assert private not in page.model_dump_json()
        async with repo.transaction():
            if ack:
                await repo.append_event(
                    session_id=str(first.source_session),
                    kind="turn",
                    event_type="turn/accepted",
                    payload={
                        "command_id": command,
                        "request_id": str(first.turn_request_id),
                        "by": "user",
                        "turn": {"id": "private-turn"},
                    },
                )
            await repo.release_leases(runner_id=runner)
            assert await repo.requeue_stale_commands() == 0
            assert not await repo.claim_commands(claimed_by=runner)
    final = await read()
    assert final.facts == first.facts
    (item,) = final.continuation.claims.items
    assert item.closed_at and item.state == ("confirmed" if ack else "check")
    assert final.continuation.claims.acknowledgement == (
        "received" if ack else "unknown"
    )
    assert "private-turn" not in final.model_dump_json()
    await call(
        db,
        desk.assign,
        staff,
        key,
        Handover(
            operation_id=uuid4(),
            revision=2,
            assignment_id=first.assignment_id,
            target=other.actor_id,
            reason="shift",
        ),
        target=other,
    )
    for person in (staff, other):
        with pytest.raises(AppException):
            await call(db, desk.inspect_issue, person, key, **kwargs)
    updated = await call(db, desk.inspect_issue, other, key)
    assert updated.continuation.claims == final.continuation.claims


async def test_history_does_not_infer_old_claims_or_cross_request_proof(
    db, monkeypatch
):
    staff, _, key, first, _, _ = await start(db, monkeypatch, "accepted")
    async with db.begin() as s:
        await s.execute(text("UPDATE workbench_turn_requests SET tracks_claims=false"))
    legacy = await call(db, desk.inspect_issue, staff, key)
    assert (
        not legacy.continuation.claims.since_submission
        and not legacy.continuation.claims.items
    )
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.acquire_leases(runner_id="fixture", ttl_seconds=30)
            await repo.claim_commands(claimed_by="fixture")
            await s.execute(
                text("UPDATE workbench_turn_claims SET request_id='neighbour'")
            )
    mismatched = await call(db, desk.inspect_issue, staff, key)
    assert mismatched.continuation.claims is None
    assert mismatched.continuation.state == "unverified"
    assert mismatched.facts == first.facts


async def test_device_hold_keeps_the_assigned_issue_and_original_snapshot(
    db, monkeypatch
):
    staff, peer, issue, original, _, _ = await start(db, monkeypatch, "accepted")
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            env = str(
                (await repo.get_session(str(original.source_session)))["environment_id"]
            )
            await repo.set_environment_status(env, "offline")
        current = await call(db, desk.inspect_issue, staff, issue)
        assert current.continuation.state == "device_hold"
        assert (
            current.facts == original.facts
            and current.observed_state == original.observed_state
        )
        assert not current.continuation.claims.items
        with pytest.raises(AppException):
            await call(db, desk.inspect_issue, peer, issue)
        async with repo.transaction():
            await repo.set_environment_status(env, "online")
        restored = await call(db, desk.inspect_issue, staff, issue)
        assert restored.continuation.state == "queued"
        assert restored.facts == original.facts


@pytest.mark.parametrize("state", ["completed", "declined", "failed"])
async def test_file_report_only_shares_the_selected_change_with_consent(
    db, monkeypatch, make_client, state
):
    staff, peer, _, _ = await setup(db, monkeypatch)
    req = uuid4()
    _, _, sid = await seed(db, root="/home/u/research/other")
    async with db() as s:
        repo = WorkbenchRepository(s)
        await SessionService(repo).accept_user_turn(
            sid, OWNER, "PRIVATE REQUEST", str(req)
        )
        async with repo.transaction():
            await repo.acquire_leases(runner_id="fixture", ttl_seconds=60)
            cmd = next(
                c
                for c in await repo.claim_commands(claimed_by="fixture")
                if c["session_id"] == sid
            )
            await repo.require_dispatch(cmd, begin=True)

            async def event(name, **fields):
                return await repo.append_event(
                    session_id=sid,
                    kind=name.split("/")[0],
                    event_type=name,
                    payload=fields,
                )

            await event(
                "turn/accepted",
                command_id=cmd["id"],
                request_id=str(req),
                by="user",
                agent_dispatch=cmd["payload"]["agent_dispatch"],
                turn={"id": "fixture-turn"},
                thread_id="fixture-thread",
            )
            item = {
                "type": "fileChange",
                "status": state,
                "id": "fixture-change",
                "changes": [
                    {
                        "path": "/home/u/research/other/notes.txt",
                        "diff": HUNK,
                        "kind": {"type": "update"},
                    }
                ],
            }

            async def edit(tid="fixture-thread", turn="fixture-turn"):
                return UUID(
                    str(
                        (
                            await event(
                                "item/completed", threadId=tid, turnId=turn, item=item
                            )
                        )["id"]
                    )
                )

            source = await edit()
            foreign = await edit("different-thread")
            other = await edit(turn="different-turn")
            await event(
                "turn/diff/updated",
                threadId="fixture-thread",
                turnId="fixture-turn",
                diff=PATCH,
            )
            await event(
                "turn/completed",
                threadId="fixture-thread",
                turn={"id": "fixture-turn", "status": "completed"},
            )

    path = f"/api/workbench/issues?request_id={req}"
    chosen = f"&file_event_id={source}&file_index=0"
    async with make_client(OWNER) as client:
        plain = (await client.get(path)).json()
        assert "file" not in plain["execution"]
        preview = await client.get(path + chosen)
        assert preview.status_code == 200
        snap = preview.json()
        assert snap["snapshot"] != plain["snapshot"]
        expected = {
            "target": "sandbox",
            "outcome": state,
            "versions": "changed" if state == "completed" else "unverified",
        }
        assert snap["execution"]["file"] == expected
        for invalid in [
            f"&file_event_id={source}",
            "&file_index=0",
            chosen[:-1] + "2",
            chosen[:-1] + "-1",
            chosen.replace(str(source), str(other)),
            chosen.replace(str(source), str(foreign)),
        ]:
            assert (await client.get(path + invalid)).status_code in (404, 422)

    def submit(body, index=0):
        return call(
            db, evidence.original_report, USER, None, req, body, None, source, index
        )

    body = OriginalReport(
        category="receipt",
        operation_id=uuid4(),
        snapshot=snap["snapshot"],
        include_execution=True,
    )
    with pytest.raises(AppException):
        await submit(body.model_copy(update={"snapshot": plain["snapshot"]}))

    async def look(key):
        await call(db, desk.assign, staff, key, Claim(operation_id=uuid4(), revision=1))
        with pytest.raises(AppException):
            await call(db, desk.inspect_issue, peer, key)
        return await call(db, desk.inspect_issue, staff, key)

    no = await submit(
        body.model_copy(
            update={
                "operation_id": uuid4(),
                "category": "progress",
                "include_execution": False,
            }
        )
    )
    assert (await look(no.issue_id)).execution is None
    yes = await submit(body)
    assert (await submit(body)).issue_id == yes.issue_id
    with pytest.raises(AppException):
        await submit(body, 1)
    saved = await look(yes.issue_id)
    assert saved.execution.file.model_dump() == expected
    for secret in (
        "notes.txt",
        "PRIVATE REQUEST",
        "revised",
        OLD,
        NEW,
        "fixture-change",
        "fixture-thread",
        str(source),
    ):
        assert secret not in saved.model_dump_json()
        assert secret not in preview.text
