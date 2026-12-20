"""Issue feedback never acquires a workbench wheel or enqueues a task."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.runtime_issue import (
    Acknowledgement,
    Change,
    Disposition,
    ExecutionSummary,
    OriginalReport,
    Progress,
    Reply,
    ReportedFile,
    ReportList,
    ReturnToWork,
    Snapshot,
)
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from app.application.workbench.commission_view import task_location
from app.application.workbench.execution_evidence import execution_evidence
from app.application.workbench.file_versions import inspect_file_versions
from app.application.workbench.program_trials import evidence as trial_evidence
from app.application.workbench.session_service import SessionService
from app.domain.security import Principal
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.infrastructure.workbench import runtime_issues as issues
from app.infrastructure.workbench.issue_approvals import approval_statuses
from app.infrastructure.workbench.issue_programs import (
    evidence_repository,
    observe_program,
)
from app.infrastructure.workbench.issue_step import step_facts, step_number
from app.infrastructure.workbench.owner_visibility import hidden_session
from app.infrastructure.workbench.repository import WorkbenchRepository


def fingerprint(*args) -> str:
    return sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()


async def _reported_execution(db, owner, task, request, attempt, session, selected):
    # Resolve only the exact attempt/acknowledgement the owner is reporting.
    # Do not select a neighbouring attempt when this one is missing or ended.
    if not (attempt or (request and session)):
        return None
    rows = (
        (
            await db.execute(
                text("""
        SELECT e.id,e.session_id,e.payload->'agent_dispatch' AS assignment
        FROM workbench_session_events e JOIN workbench_sessions s ON s.id=e.session_id
        WHERE s.owner_actor_id=:owner AND (
            (e.task_id=:task AND e.attempt_id=:attempt AND e.event_type='attempt/opened')
            OR (e.session_id=:session AND e.event_type='turn/accepted'
                AND e.payload->>'request_id'=:request))
        LIMIT 2
    """),
                dict(
                    owner=owner,
                    task=task,
                    attempt=attempt,
                    session=session,
                    request=str(request) if request else None,
                ),
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != 1:
        return None
    source = rows[0]
    if selected and source.id != selected.id:
        return None
    try:
        repo = await evidence_repository(db, owner, task)
        if repo.browser_view:
            record = await execution_evidence(
                repo, str(source.session_id), str(source.id), str(owner)
            )
        else:
            original = await repo.get_task(str(task), owner_actor_id=str(owner))
            if str(original["session_id"]) != str(source.session_id):
                return None
            record, _ = await trial_evidence(
                repo, str(owner), original, await repo.get_attempt(str(attempt))
            )
    except (NotFound, StaleStateVersion):
        return None
    if record.path == "unknown":
        return None
    return record, source.assignment or {}


def _execution_summary(record, duty, selected):
    model = "unknown"
    if record.path == "program":
        model = "not_required"
    elif record.model_source == "conflict":
        model = "conflict"
    elif record.planned and record.reported_model and record.reported_provider:
        model = (
            "matched"
            if (
                record.planned.model == record.reported_model
                and record.planned.provider == record.reported_provider
            )
            else "different"
        )
    # The summary has no free-text field. Never include model names, tool
    # names, prompts, prices, private agent ids or connection references.
    try:
        return ExecutionSummary.model_validate(
            {
                **(
                    {
                        "selected": {
                            "number": selected.number,
                            "opened_at": selected.created_at,
                            "member": record.member,
                            "isolation": record.isolation_check,
                            "comparison": record.family_check,
                            "operation": record.operation_status,
                        }
                    }
                    if selected
                    else {}
                ),
                "duty": "program" if record.path == "program" else duty.get("ai_role"),
                "phase": duty.get("role_phase"),
                "definition_version": duty.get("definition_version"),
                "role_version": duty.get("role_version"),
                "model": model,
                "family": "not_required"
                if record.path == "program"
                else ("verified" if record.reported_family else "unknown"),
                "operations": "reported"
                if record.calls or record.operation_status == "succeeded"
                else "unknown",
                "debit": "reported" if record.ledger_amount is not None else "unknown",
            }
        )
    except ValueError:
        return None


async def _selected_attempt(db, owner, task, event):
    # The assignment and visibility checks still run against the original
    # receipt in execution_evidence. Never use current_step to locate it.
    return await issues._one(
        db,
        """
        SELECT e.id, e.attempt_id, e.created_at, (
            SELECT count(*) FROM workbench_session_events earlier
            WHERE earlier.session_id=e.session_id AND earlier.task_id=e.task_id
              AND earlier.kind='task' AND earlier.event_type='attempt/opened'
              AND earlier.cursor<=e.cursor
        ) AS number
        FROM workbench_session_events e
        JOIN workbench_tasks t ON t.id=e.task_id AND t.session_id=e.session_id
        JOIN workbench_attempts a ON a.task_id=t.id AND a.id=e.attempt_id AND a.session_id=t.session_id
        WHERE t.owner_actor_id=:owner AND t.id=:task AND e.id=:event
          AND e.kind='task' AND e.event_type='attempt/opened'
        """,
        owner=owner,
        task=task,
        event=event,
    )


async def _reported_file(db, owner, task, selected, receipt, record, file_event, index):
    """Resolve only the selected native event. Device receipts stay on Link."""
    repo = WorkbenchRepository(db, browser_view=True)
    sid = record.session_id
    source = str(file_event)
    if index is None or index < 0 or record.path != "agent":
        raise NotFoundError()
    try:
        view, row = await inspect_file_versions(repo, sid, source, str(owner))
    except (NotFound, StaleStateVersion):
        raise NotFoundError() from None
    item = row["payload"]["item"]
    changes = item.get("changes")
    if (
        not view.thread_id
        or not view.turn_id
        or not isinstance(changes, list)
        or index >= len(changes)
        or not isinstance(changes[index], dict)
        or not isinstance(changes[index].get("path"), str)
        or not changes[index]["path"]
        or item.get("status") not in ("completed", "failed", "declined")
    ):
        raise NotFoundError()
    if task:
        if not selected:
            raise NotFoundError()
        links = await repo.task_file_origins(str(task), owner_actor_id=str(owner))
        if not any(
            link["change_id"] == source
            and link["opening_id"] == record.source_id
            and link["attempt_id"] == str(selected.attempt_id)
            for link in links
        ):
            raise NotFoundError()
    else:
        if (
            not receipt
            or receipt["kind"] != "work"
            or row["task_id"]
            or row["attempt_id"]
            or receipt["accepted_thread"] != view.thread_id
            or receipt["turn_id"] != view.turn_id
            or receipt["accepted_command"] != str(receipt["command_id"])
            or not await issues._claim_history(db, receipt, None)
        ):
            raise NotFoundError()
        # A neighbouring request or an expert attempt can reuse a turn id.
        observed = await repo.execution_observations(
            sid, view.turn_id, view.thread_id, after_cursor=receipt["cursor"]
        )
        if not any(o["event_id"] == source for o in observed):
            raise NotFoundError()
    version = next((v for v in view.versions if v.index == index), None)
    return ReportedFile(
        target="attempt" if task else "sandbox",
        outcome=item["status"],
        versions=(
            "unverified"
            if version is None
            else "created"
            if version.before is None
            else "deleted"
            if version.after is None
            else "changed"
        ),
    )


async def _snapshot(
    db,
    owner,
    task,
    request,
    event=None,
    file_event=None,
    file_index=None,
    *,
    lock=False,
):
    if (file_event is None) != (file_index is None):
        raise ValidationError()
    if (task is None) == (request is None) or (event and not task):
        raise ValidationError()
    facts: dict = {}
    session = None
    row = None
    if task:
        if lock:
            await issues._one(
                db,
                "SELECT id FROM workbench_tasks WHERE owner_actor_id=:owner AND id=:task FOR SHARE",
                owner=owner,
                task=task,
            )
        t = await issues._task(db, owner, task)
        status, observed = t.state, t.updated_at
        facts = {"revision": str(t.state_version), "step_index": str(t.current_step)}
        if not event:
            facts.update(await step_facts(db, owner, task, t.state_version))
        if t.active_attempt_id:
            facts["attempt_id"] = str(t.active_attempt_id)
    else:
        repo = WorkbenchRepository(db, browser_view=True)
        if lock:
            await repo.lock_turn_request(str(owner), str(request))
        row = await repo.accepted_request(str(owner), str(request))
        status, observed = "unconfirmed", None
        if row:
            session = row["session_id"]
            await issues._one(
                db,
                f"""
                SELECT id FROM workbench_sessions s WHERE s.id=:sid AND s.owner_actor_id=:owner
                  AND s.archived_at IS NULL AND NOT {hidden_session("s")}
                  AND (s.project_id IS NULL OR EXISTS (SELECT FROM workbench_projects p
                      WHERE p.id=s.project_id AND p.owner_actor_id=:owner))
                  {"FOR SHARE" if lock else ""}
            """,
                sid=session,
                owner=owner,
            )
            status = SessionService._turn_receipt(row, progress=True)["status"]
            observed = row["created_at"]
            facts = {
                "command_id": str(row["command_id"]),
                "cursor": str(row["cursor"]),
                "dispatch": row["dispatch_state"] or "unknown",
                "acknowledged": "yes"
                if row["ack_count"] == 1 and row["turn_id"]
                else "unknown",
            }
            proof = await issues._one(
                db,
                """
                SELECT EXISTS (SELECT FROM workbench_session_events e WHERE e.session_id=:sid
                    AND e.cursor=:cursor AND e.event_type='turn/requested'
                    AND e.payload->>'request_id'=:request) AS message
            """,
                sid=session,
                cursor=row["cursor"],
                request=str(request),
            )
            facts["message"] = "yes" if proof.message else "unknown"
    rows = await db.execute(
        text("""
        SELECT * FROM runtime_issue WHERE owner_id=:owner AND (task_id=:task OR turn_request_id=:turn)
        ORDER BY received_at DESC,id
    """),
        dict(owner=owner, task=task, turn=request),
    )
    selected = await _selected_attempt(db, owner, task, event) if event else None
    observed_execution = await _reported_execution(
        db,
        owner,
        task,
        request,
        selected.attempt_id if selected else facts.get("attempt_id"),
        session,
        selected,
    )
    execution = None
    if request and session:
        facts["usage"] = "unknown"
    if observed_execution is not None:
        record, duty = observed_execution
        execution = _execution_summary(record, duty, selected)
        reported_attempt = selected.attempt_id if selected else facts.get("attempt_id")
        if execution and task and reported_attempt:
            if record.operation_status:
                observation = await observe_program(
                    db,
                    owner,
                    task,
                    reported_attempt,
                    expected_status=record.operation_status,
                )
                if observation:
                    if lock:
                        # Serialize report submission with erasure of this version.
                        # A later report can still share historical receipts.
                        await db.execute(
                            text("""
                            SELECT 1 FROM workbench_registry_sources
                            WHERE owner_actor_id=:owner AND source_id=:source_id
                              AND version=:version AND digest=:digest FOR SHARE
                            """),
                            dict(
                                owner=observation.owner,
                                **observation.target.model_dump(),
                            ),
                        )
                    execution.program = observation.receipt
                    facts["program_scope"] = observation.scope
            approvals, approval_scope = await approval_statuses(
                db, owner, task, reported_attempt
            )
            if approvals:
                execution.approvals = approvals
                facts["approval_scope"] = approval_scope
        # Consent covers only the presence of usage, never the amount.
        if request and session and record.reported_tokens is not None:
            facts.update(usage="reported", usage_basis="execution")
    if (selected or file_event) and not execution:
        raise NotFoundError()
    if file_event and execution and observed_execution:
        execution.file = await _reported_file(
            db,
            owner,
            task,
            selected,
            row,
            observed_execution[0],
            file_event,
            file_index,
        )
    preview = Snapshot(
        execution=execution,
        status=status,
        observed_at=observed,
        snapshot=fingerprint(
            owner,
            task,
            request,
            session,
            status,
            observed,
            facts,
            *([event] if event else []),
            *([file_event, file_index] if file_event else []),
            *(
                [execution.model_dump(mode="json", exclude_unset=True)]
                if execution
                else []
            ),
        ),
        items=[issues._ack(r) for r in rows.mappings()],
    )
    return preview, facts, session


async def preview(
    db: AsyncSession,
    owner: UUID,
    task: UUID | None,
    request: UUID | None,
    event: UUID | None = None,
    file_event: UUID | None = None,
    file_index: int | None = None,
) -> Snapshot:
    return (await _snapshot(db, owner, task, request, event, file_event, file_index))[0]


async def original_report(
    db: AsyncSession,
    owner: UUID,
    task: UUID | None,
    request: UUID | None,
    body: OriginalReport,
    event: UUID | None = None,
    file_event: UUID | None = None,
    file_index: int | None = None,
) -> Acknowledgement:
    # Keep pre-upgrade operation digests valid when no new disclosure is requested.
    digest = fingerprint(
        task,
        request,
        *([event] if event else []),
        *(
            [file_event, file_index]
            if file_event is not None or file_index is not None
            else []
        ),
        body.model_dump(
            exclude=set() if body.include_execution else {"include_execution"}
        ),
    )
    async with db.begin():
        await issues._serialize(db, owner, body.operation_id)
        replay = (
            (
                await db.execute(
                    text("""
            SELECT i.*,e.request_digest FROM runtime_issue_source e JOIN runtime_issue i ON i.id=e.issue_id
            WHERE e.actor_id=:owner AND e.operation_id=:op AND e.source='workbench' AND i.owner_id=:owner
        """),
                    dict(owner=owner, op=body.operation_id),
                )
            )
            .mappings()
            .first()
        )
        if replay:
            if replay.request_digest != digest:
                raise ConcurrencyConflictError(code="report_conflict")
            return issues._ack(replay)
        snap, facts, session = await _snapshot(
            db, owner, task, request, event, file_event, file_index, lock=True
        )
        if body.snapshot != snap.snapshot:
            raise ConcurrencyConflictError(code="source_changed")
        summary = None
        if not body.include_execution:
            facts.pop("approval_scope", None)
            facts.pop("program_scope", None)
        if body.include_execution:
            if snap.execution is None:
                raise ConcurrencyConflictError(code="source_changed")
            summary = snap.execution.model_dump(mode="json", exclude_unset=True)
        new = uuid4()
        args = dict(
            id=new,
            owner=owner,
            task=task,
            request=request,
            sid=session,
            category=body.category,
            rev=int(facts["revision"]) if task else None,
            step=int(facts.pop("step_index")) if task else None,
            attempt=facts.get("attempt_id"),
            state=snap.status,
            observed=snap.observed_at or datetime.now(UTC),
            facts=json.dumps({**facts, "execution": summary} if summary else facts),
        )
        await db.execute(
            text("""
            INSERT INTO runtime_issue(id,owner_id,task_id,task_revision,attempt_id,step_index,category,
                observed_state,observed_at,turn_request_id,source_session,facts)
            VALUES(:id,:owner,:task,:rev,:attempt,:step,:category,:state,:observed,:request,:sid,CAST(:facts AS jsonb))
            ON CONFLICT DO NOTHING
        """),
            args,
        )
        row = await issues._one(
            db,
            """
            SELECT * FROM runtime_issue WHERE owner_id=:owner AND category=:category
            AND ((task_id=:task AND task_revision=:rev) OR turn_request_id=:request) FOR UPDATE
        """,
            **args,
        )
        if row.closed_at:
            raise ConcurrencyConflictError(code="issue_closed")
        if (
            row.id != new
            and body.include_execution
            and (
                row.facts.get("execution") != summary
                or row.facts.get("approval_scope") != facts.get("approval_scope")
                or row.facts.get("program_scope") != facts.get("program_scope")
            )
        ):
            # A duplicate report cannot expand an existing assignment's evidence.
            raise ConcurrencyConflictError(code="source_changed")
        await db.execute(
            text("""
            INSERT INTO runtime_issue_source(source,actor_id,operation_id,issue_id,explanation,request_digest)
            VALUES ('workbench',:owner,:op,:issue,:explanation,:digest)
        """),
            dict(
                owner=owner,
                op=body.operation_id,
                issue=row.id,
                explanation=body.explanation,
                digest=digest,
            ),
        )
        if row.id != new and body.explanation:
            row = await issues._one(
                db,
                """
                UPDATE runtime_issue SET revision=revision+1 WHERE id=:issue RETURNING *
            """,
                issue=row.id,
            )
        if row.id == new or body.explanation:
            await issues._event(db, row, "report", actor=owner)
        return issues._ack(row)


async def _owner_issue(db, owner, key, *, lock=False):
    row = await issues._one(
        db,
        f"""
        SELECT * FROM runtime_issue WHERE id=:key AND owner_id=:owner {"FOR UPDATE" if lock else ""}
    """,
        key=key,
        owner=owner,
    )
    available = await db.scalar(
        text(f"""
        SELECT EXISTS(SELECT FROM runtime_issue i {issues.BINDING} WHERE i.id=:key AND i.owner_id=:owner)
    """),
        dict(key=key, owner=owner),
    )
    return row, bool(available)


def _piece(row, kind):
    if kind == "status":
        return {
            "status": row.observed_state,
            "observed_at": row.observed_at.isoformat(),
        }
    if kind == "receipt":
        if row.task_id:
            number = step_number(row)
            return {
                "task_revision": str(row.task_revision),
                **({"step": str(number)} if number else {}),
            }
        return {
            k: v
            for k, v in issues.receipt_view(row, row.facts).items()
            if k in {"message", "dispatch", "usage", "acknowledged"}
        } or None
    return None


async def my_reports(db: AsyncSession, owner: UUID, after: UUID | None) -> ReportList:
    clause = ""
    if after is not None:
        clause = " AND (received_at,id)<(SELECT received_at,id FROM runtime_issue WHERE id=:after AND owner_id=:owner)"
    rows = (
        (
            await db.execute(
                text(f"""
        SELECT * FROM runtime_issue WHERE owner_id=:owner {clause}
        ORDER BY received_at DESC,id DESC LIMIT 21
    """),
                dict(owner=owner, after=after),
            )
        )
        .mappings()
        .all()
    )
    return ReportList(
        items=[issues._ack(r) for r in rows[:20]],
        after=rows[19].id if len(rows) > 20 else None,
    )


async def progress(db: AsyncSession, owner: UUID, key: UUID) -> Progress:
    async with db.begin():
        row, available = await _owner_issue(db, owner, key, lock=True)
        notes, pending = await issues.feedback(db, row, available=available)
        piece = (
            next(
                (
                    e.piece
                    for e in notes
                    if e.evidence_id == pending and e.action == "ask"
                ),
                None,
            )
            if pending
            else None
        )
        origin = None
        if available and row.task_id:
            try:
                location = await task_location(
                    WorkbenchRepository(db), str(owner), str(row.task_id)
                )
            except NotFound:
                pass
            else:
                origin = ReturnToWork(
                    session_id=location["session_id"],
                    project_id=location["project_id"],
                    kind=location["kind"],
                    commission_id=location["commission_id"],
                    task_id=row.task_id,
                    task_revision=row.task_revision,
                    step=row.facts.get("reported_step"),
                    request_id=None,
                )
        elif available and row.turn_request_id:
            source = (
                (
                    await db.execute(
                        text(f"""
                SELECT s.id,s.kind,s.project_id FROM workbench_sessions s
                JOIN workbench_turn_requests r ON r.session_id=s.id AND r.owner_actor_id=s.owner_actor_id
                WHERE s.owner_actor_id=:owner AND s.archived_at IS NULL AND NOT {hidden_session("s")}
                AND (s.project_id IS NULL OR EXISTS(SELECT FROM workbench_projects p WHERE p.id=s.project_id AND p.owner_actor_id=:owner AND p.archived_at IS NULL))
                AND r.request_id=:request
            """),
                        dict(owner=owner, request=str(row.turn_request_id)),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if source:
                origin = ReturnToWork(
                    session_id=source.id,
                    project_id=source.project_id,
                    kind=source.kind,
                    commission_id=None,
                    task_id=None,
                    task_revision=None,
                    step=None,
                    request_id=row.turn_request_id,
                )
        return Progress(
            origin=origin,
            issue_id=key,
            revision=row.revision,
            closed=row.closed_at is not None,
            available=available,
            pending=pending,
            preview=_piece(row, piece),
            feedback=notes,
        )


async def find_report(
    db: AsyncSession, owner: UUID, operation: UUID
) -> Acknowledgement:
    return issues._ack(
        await issues._one(
            db,
            """
        SELECT i.* FROM runtime_issue_source s JOIN runtime_issue i ON i.id=s.issue_id
        WHERE s.source='workbench' AND s.actor_id=:owner AND i.owner_id=:owner AND s.operation_id=:op
    """,
            owner=owner,
            op=operation,
        )
    )


async def _prior(db, actor, op, key, digest):
    entry = (
        (
            await db.execute(
                text("""
        SELECT issue_id,revision,request_digest FROM runtime_issue_event WHERE actor_id=:actor AND operation_id=:op
    """),
                dict(actor=actor, op=op),
            )
        )
        .mappings()
        .first()
    )
    if entry and (entry.issue_id != key or entry.request_digest != digest):
        raise ConcurrencyConflictError(code="operation_conflict")
    return Change(operation_id=op, revision=entry.revision) if entry else None


async def _write(db, row, actor, body, digest, *, check=None):
    action = "answer" if isinstance(body, Reply) else body.action
    if row.closed_at or row.revision != body.revision or not row.assignment_id:
        raise ConcurrencyConflictError(code="issue_changed")
    notes, pending = await issues.feedback(db, row)
    if action == "decline":
        source = await issues.service_origin(db, row)
        if not source or not source.can_decline:
            raise ForbiddenError(code="invalid_refusal")
    if action in ("answer", "withdraw"):
        if not pending or pending != body.evidence_id:
            raise ConcurrencyConflictError(code="evidence_changed")
    elif pending and action in ("ask", "close"):
        raise ConcurrencyConflictError(code="evidence_pending")
    fragment = None
    if isinstance(body, Reply):
        ask = next(e for e in notes if e.action == "ask" and e.evidence_id == pending)
        if body.piece:
            if body.piece != ask.piece or not (fragment := _piece(row, body.piece)):
                raise ForbiddenError(code="piece_not_requested")
    else:
        if not await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM runtime_issue_event WHERE issue_id=:id AND revision=:rev
               AND (action='report' OR assignment_id=:assignment))
        """),
            dict(id=row.id, rev=body.basis_revision, assignment=row.assignment_id),
        ):
            raise ForbiddenError(code="invalid_basis")
        if body.piece and (
            await issues.service_origin(db, row) or not _piece(row, body.piece)
        ):
            raise ValidationError(code="piece_unavailable")
    updated = await issues._one(
        db,
        """
        UPDATE runtime_issue SET revision=revision+1,closed_at=CASE WHEN :closing THEN clock_timestamp() END
        WHERE id=:key AND revision=:rev AND assignment_id=:assignment AND assigned_until>clock_timestamp()
            AND closed_at IS NULL RETURNING *
    """,
        closing=action in ("close", "decline"),
        key=row.id,
        rev=body.revision,
        assignment=row.assignment_id,
    )
    await issues._event(
        db,
        updated,
        action,
        actor=actor,
        operation=body.operation_id,
        digest=digest,
        reason=str(body.basis_revision) if isinstance(body, Disposition) else None,
        check=check,
    )
    await db.execute(
        text("""
        INSERT INTO runtime_issue_feedback(issue_id,revision,evidence_id,message,next_step,piece,fragment,unavailable)
        VALUES(:id,:rev,:evidence,:message,:next,:piece,CAST(:fragment AS jsonb),:unavailable)
    """),
        dict(
            id=row.id,
            rev=updated.revision,
            evidence=uuid4() if action == "ask" else body.evidence_id,
            message=body.message,
            next=body.next_step if isinstance(body, Disposition) else None,
            piece=body.piece,
            fragment=json.dumps(fragment) if fragment else None,
            unavailable=body.unavailable if isinstance(body, Reply) else False,
        ),
    )
    return Change(operation_id=body.operation_id, revision=updated.revision)


async def reply(db: AsyncSession, owner: UUID, key: UUID, body: Reply) -> Change:
    digest = fingerprint("reply", key, body.model_dump())
    async with db.begin():
        return await record_reply(db, owner, key, body, digest)


async def record_reply(
    db: AsyncSession, owner: UUID, key: UUID, body: Reply, digest: str
) -> Change:
    await issues._serialize(db, owner, body.operation_id)
    row, available = await _owner_issue(db, owner, key, lock=True)
    prior = await _prior(db, owner, body.operation_id, key, digest)
    if prior:
        return prior
    if not available:
        raise ForbiddenError()
    return await _write(db, row, owner, body, digest)


async def disposition(
    db: AsyncSession, staff: Principal, key: UUID, body: Disposition, *, recheck=None
) -> Change:
    actor = issues._runtime(staff)
    digest = fingerprint("disposition", key, body.model_dump())
    async with db.begin():
        first = await issues._lookup(db, key, actor)
        if first.assignee != actor or first.assignment_id != body.assignment_id:
            raise ForbiddenError(code="assignment_changed")
    proof = await issues._verify(db, first, staff, "disposition")
    if recheck is not None:
        await recheck()
    async with db.begin():
        await issues._serialize(db, actor, body.operation_id)
        issues._runtime(staff)
        row = await issues._lookup(db, key, actor, lock=True)
        if row.assignee != actor or row.assignment_id != body.assignment_id:
            raise ForbiddenError(code="assignment_changed")
        await issues._one(
            db,
            """
             SELECT id FROM auth_user WHERE id=:actor AND session_epoch=:epoch AND active
             AND surface='admin' AND organization='sunmoon-staff' AND issuer=:issuer AND subject=:subject FOR SHARE
        """,
            actor=actor,
            epoch=staff.session_epoch,
            issuer=staff.issuer,
            subject=staff.subject,
        )
        prior = await _prior(db, actor, body.operation_id, key, digest)
        if prior:
            return prior
        issues._unchanged(first, row)
        return await _write(db, row, actor, body, digest, check=proof)
