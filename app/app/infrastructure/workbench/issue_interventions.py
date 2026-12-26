"""A platform decision belongs to one assigned incident and one authorized target."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import text

from app.application.dto.runtime_issue import InterventionCommand, InterventionReceipt
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.application.ports.program_observations import AssignedIssue
from app.application.workbench import program_interventions as policy
from app.domain.security.staff_policy import VERSION
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.program_controls import PlatformChange
from app.infrastructure.workbench import runtime_issues as issues
from app.infrastructure.workbench.issue_programs import reported_program
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.skill_executor import configured_executor
from core.config import get_settings


def _assigned(row, staff):
    actor = issues._runtime(staff)
    if (
        row.closed_at
        or row.location_id
        or row.assignee != actor
        or not row.assignment_id
        or row.assigned_until <= datetime.now(UTC)
    ):
        raise NotFoundError()
    return actor


async def _checked(db, staff, key, action):
    async with db.begin():
        row = await issues._lookup(db, key, issues._runtime(staff))
        _assigned(row, staff)
    return row, await issues._verify(db, row, staff, action)


async def _current(db, staff, first):
    row = await issues._lookup(db, first.id, issues._runtime(staff), lock=True)
    issues._unchanged(first, row)
    _assigned(row, staff)
    return row


async def _saved(db, staff, issue, operation, proof=None):
    actor = _assigned(issue, staff)
    row = (
        (
            await db.execute(
                text("""
        SELECT i.issue_id,i.assignment_id,i.call_id,coalesce(c.version,e.reported_version) AS version,
               coalesce(c.revision,e.revision) AS revision,coalesce(c.action,e.action) AS action,
               coalesce(c.command_digest,e.command_digest) AS command_digest,c.remains_disabled,
               coalesce(c.changed_at,e.changed_at) AS changed_at
        FROM workbench_program_interventions i
        LEFT JOIN workbench_program_changes c
          ON c.owner_actor_id=i.owner_actor_id AND c.operation_id=i.notice_id
        LEFT JOIN workbench_environment_restrictions e ON e.id=i.restriction_id
        WHERE i.actor_id=:actor AND i.operation_id=:op
    """),
                dict(actor=actor, op=operation),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return None
    if (
        row.issue_id != issue.id
        or row.assignment_id != issue.assignment_id
        or str(row.call_id)
        != (((issue.facts.get("execution") or {}).get("program") or {}).get("call_id"))
    ):
        raise NotFoundError()
    if proof is not None and proof != row.command_digest:
        raise ConcurrencyConflictError(code="operation_conflict")
    return InterventionReceipt(
        operation_id=operation,
        issue_id=issue.id,
        call_id=row.call_id,
        version=row.version,
        revision=row.revision,
        action=row.action,
        changed_at=row.changed_at,
        state="disabled"
        if row.remains_disabled or row.action in ("suspend", "suspend_environment")
        else "active",
    )


async def receipt(db, staff, key, operation):
    first, _ = await _checked(db, staff, key, "receipt")
    async with db.begin():
        issue = await _current(db, staff, first)
        saved = await _saved(db, staff, issue, operation)
        if not saved:
            raise NotFoundError()
        return saved


async def _review(db, repo, staff, issue, cmd, *, lock):
    reported = await reported_program(db, issue)
    if not reported:
        raise NotFoundError()
    settings = get_settings()
    try:
        assigned = AssignedIssue.model_validate(issue)
        current = await policy.review(
            repo,
            settings.workbench_program_interventions,
            _assigned(issue, staff),
            assigned,
            reported,
            environment=cmd.action in ("suspend_environment", "reopen_environment"),
            lock=lock,
        )
        current = policy.confirm(current, assigned, reported, cmd)
        image = await policy.verified_environment(
            repo, settings.workbench_program_access, reported, current
        )
    except (ValueError, WorkbenchError) as exc:
        raise ConcurrencyConflictError(code="program_recheck_required") from exc
    return reported, current, image


async def decide(db, staff, key, cmd: InterventionCommand, *, recheck):
    first, check = await _checked(db, staff, key, "disposition")
    actor = _assigned(first, staff)
    repo = WorkbenchRepository(db)
    proof = digest([str(key), str(actor), cmd.model_dump(mode="json")])
    # Only reopening consults the provider. Never hold a DB lock during I/O,
    # and do not ask about current supply on a retry of an existing decision.
    offered = None
    if cmd.action in ("reopen", "reopen_environment"):
        async with db.begin():
            issue = await _current(db, staff, first)
            saved = await _saved(db, staff, issue, cmd.operation_id, proof)
            if saved:
                return saved
            _, _, offered = await _review(db, repo, staff, issue, cmd, lock=False)
        executor = configured_executor(get_settings())
        if not offered or not executor or not await executor.offers(offered):
            raise ConcurrencyConflictError(code="program_environment_unavailable")
        check = await issues._verify(db, first, staff, "disposition")
    await recheck()
    async with db.begin():
        await issues._serialize(db, actor, cmd.operation_id)
        issue = await _current(db, staff, first)
        saved = await _saved(db, staff, issue, cmd.operation_id, proof)
        if saved:
            return saved
        reported, current, image = await _review(db, repo, staff, issue, cmd, lock=True)
        if offered != image:
            raise ConcurrencyConflictError(code="program_recheck_required")
        # The owner can acknowledge their notice without obtaining the
        # operator's receipt number, identity or internal explanation.
        restriction = notice = None
        if cmd.action in ("suspend_environment", "reopen_environment"):
            restriction = uuid4()
            await repo.restrict_environment(restriction, cmd, proof, current.preview)
        else:
            notice = uuid4()
            change = PlatformChange(
                **reported.target.model_dump(),
                revision=cmd.revision,
                operation_id=notice,
                action=cmd.action,
                impact_digest=cmd.preview,
            )
            await repo.change_program(
                issue.owner_id,
                change,
                proof,
                current.preview.impact,
                image.fingerprint() if image else None,
            )
        await db.execute(
            text("""
            INSERT INTO workbench_program_interventions(
                actor_id,operation_id,owner_actor_id,notice_id,restriction_id,issue_id,issue_revision,
                assignment_id,call_id,check_id,role,policy,grant_digest,reason)
            VALUES(:actor,:op,:owner,:notice,:restriction,:issue,:revision,:assignment,:call,
                   :check,:role,:policy,:grant,:reason)
        """),
            dict(
                actor=actor,
                op=cmd.operation_id,
                owner=issue.owner_id,
                notice=notice,
                restriction=restriction,
                issue=issue.id,
                revision=issue.revision,
                assignment=issue.assignment_id,
                call=cmd.call_id,
                check=check,
                role=issues.ROLE,
                policy=VERSION,
                grant=digest(current.grant.model_dump(mode="json")),
                reason=cmd.reason,
            ),
        )
        if (
            current.grant not in get_settings().workbench_program_interventions
            or not policy.permits(
                current.grant,
                _assigned(issue, staff),
                AssignedIssue.model_validate(issue),
                reported,
            )
        ):
            raise ForbiddenError(code="program_authority_required")
        result = await _saved(db, staff, issue, cmd.operation_id, proof)
        if result is None:
            raise ConcurrencyConflictError(code="program_recheck_required")
        return result
