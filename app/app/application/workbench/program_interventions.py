"""Review a reported version under a time-limited, action-specific grant."""

from dataclasses import dataclass
from datetime import UTC, datetime

from app.application.dto.runtime_issue import InterventionPreview
from app.application.errors.exceptions import ConcurrencyConflictError, ForbiddenError
from app.application.workbench.program_controls import review_version
from app.application.workbench.program_environment_requests import selected_image
from app.domain.workbench.capabilities import digest
from app.domain.workbench.program_controls import InterventionGrant
from app.domain.workbench.program_execution import program_environment
from app.domain.workbench.registry_sources import ProgramContract


@dataclass(frozen=True)
class Review:
    preview: InterventionPreview
    grant: InterventionGrant
    verified_contract: dict | None


def permits(grant, actor, issue, reported):
    return (
        actor == grant.actor_id
        and actor != issue.owner_id
        and issue.assignee == actor
        and issue.id == grant.issue_id
        and not issue.closed_at
        and reported.actor == reported.owner == issue.owner_id
        and reported.receipt.call_id == grant.call_id
        and reported.target == grant.target
        and grant.expires_at > datetime.now(UTC)
    )


async def review(repo, grants, actor, issue, reported, *, lock=False):
    matches = [g for g in grants if permits(g, actor, issue, reported)]
    if not matches:
        return None
    if lock:
        await repo.lock_direct_source(reported.owner, reported.target.source_id)
    view, row = await review_version(repo, reported.owner, reported.target, lock=lock)
    if view.state == "withdrawn":
        return None
    action = "reopen" if view.suspended else "suspend"
    active = [
        g for g in matches if g.action == action and permits(g, actor, issue, reported)
    ]
    if len(active) != 1:
        return None
    grant = active[0]
    owner_disabled = row.owner_disabled_at is not None
    signature = digest(
        [
            str(issue.assignment_id),
            issue.revision,
            reported.scope,
            view.impact_digest,
            owner_disabled,
            grant.model_dump(mode="json"),
        ]
    )
    return Review(
        InterventionPreview(
            action=grant.action,
            revision=view.revision,
            impact=view.impact,
            owner_disabled=owner_disabled,
            preview=signature,
        ),
        grant,
        row.program_contract if row.verified else None,
    )


def confirm(current: Review | None, issue, reported, cmd) -> Review:
    if current is None:
        raise ForbiddenError(code="program_authority_required")
    data = current.preview
    if (
        cmd.assignment_id != issue.assignment_id
        or cmd.issue_revision != issue.revision
        or cmd.call_id != reported.receipt.call_id
        or cmd.version != reported.target.version
        or cmd.revision != data.revision
        or cmd.preview != data.preview
        or cmd.action != data.action
    ):
        raise ConcurrencyConflictError(code="program_preview_changed")
    return current


async def verified_environment(repo, grants, reported, current):
    """A lift never runs a probe or the original program as the maintainer."""
    if current.preview.action != "reopen":
        return None
    impact = current.preview.impact
    if not current.verified_contract or impact.calls or impact.unverified:
        raise ConcurrencyConflictError(code="program_recheck_required")
    contract = ProgramContract.model_validate(current.verified_contract)
    if reported.image:
        selected = await selected_image(
            repo,
            grants,
            reported.actor,
            reported.owner,
            reported.target,
            contract.environment,
            lock=True,
        )
        if selected != reported.image:
            raise ConcurrencyConflictError(code="program_recheck_required")
    return program_environment(contract.environment, reported.image)
