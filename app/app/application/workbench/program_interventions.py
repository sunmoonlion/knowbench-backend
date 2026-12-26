"""Review a reported version or its cloud environment under a time-limited, action-specific grant."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.application.dto.runtime_issue import InterventionCommand, InterventionPreview
from app.application.errors.exceptions import ConcurrencyConflictError, ForbiddenError
from app.application.ports.program_observations import AssignedIssue, ProgramObservation
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.program_controls import program_impact, review_version
from app.application.workbench.program_environment_requests import selected_image
from app.domain.workbench.capabilities import digest
from app.domain.workbench.environment_checks import EnvironmentAccess, verified_image
from app.domain.workbench.program_controls import (
    EnvironmentGrant,
    InterventionGrant,
    ProgramImpact,
)
from app.domain.workbench.program_execution import program_environment
from app.domain.workbench.registry_sources import ProgramContract
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ScriptEnvironment,
    program_baseline,
)


@dataclass(frozen=True)
class Review:
    preview: InterventionPreview
    grant: InterventionGrant | EnvironmentGrant
    verified_contract: dict[str, Any] | None


def permits(
    grant: InterventionGrant | EnvironmentGrant,
    actor: UUID,
    issue: AssignedIssue,
    reported: ProgramObservation,
) -> bool:
    return (
        actor == grant.actor_id
        and actor != issue.owner_id
        and issue.assignee == actor
        and issue.id == grant.issue_id
        and not issue.closed_at
        and reported.actor == reported.owner == issue.owner_id
        and reported.receipt.call_id == grant.call_id
        and (
            (reported.image or program_baseline()).fingerprint()
            == grant.target.fingerprint
            if isinstance(grant, EnvironmentGrant)
            else reported.target == grant.target
        )
        and grant.expires_at > datetime.now(UTC)
    )


async def review(
    repo: WorkbenchStore,
    grants: Sequence[InterventionGrant | EnvironmentGrant],
    actor: UUID,
    issue: AssignedIssue,
    reported: ProgramObservation,
    *,
    environment: bool,
    lock: bool = False,
) -> Review | None:
    matches = [
        g
        for g in grants
        if isinstance(g, EnvironmentGrant) == environment
        and permits(g, actor, issue, reported)
    ]
    if not matches:
        return None
    fingerprint = None
    if environment:
        fingerprint = (reported.image or program_baseline()).fingerprint()
        revision = await repo.environment_revision(
            fingerprint, lock=lock, exclusive=True
        )
        facts = await repo.environment_impact(fingerprint, lock=lock)
        versions = facts.get("versions", (0,))[0]
        if not versions and not revision % 2:
            return None
        impact = program_impact(facts)
        action = "reopen_environment" if revision % 2 else "suspend_environment"
        evidence = digest([fingerprint, revision, facts])
        row = await repo.program_control(str(reported.owner), reported.target)
    else:
        if lock:
            await repo.lock_direct_source(
                str(reported.owner), reported.target.source_id
            )
        view, row = await review_version(
            repo, str(reported.owner), reported.target, lock=lock
        )
        if row.withdrawn_at is not None:
            return None
        action = "reopen" if view.suspended else "suspend"
        revision, impact, evidence, versions = (
            view.revision,
            ProgramImpact.model_validate(view.impact.model_dump(exclude={"uses"})),
            view.impact_digest,
            1,
        )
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
            evidence,
            owner_disabled,
            grant.model_dump(mode="json"),
        ]
    )
    return Review(
        InterventionPreview(
            action=grant.action,
            revision=revision,
            fingerprint=fingerprint,
            versions=versions,
            impact=impact,
            owner_disabled=owner_disabled,
            preview=signature,
        ),
        grant,
        row.program_contract if row.verified else None,
    )


def confirm(
    current: Review | None,
    issue: AssignedIssue,
    reported: ProgramObservation,
    cmd: InterventionCommand,
) -> Review:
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


async def _check_bindings(
    repo: WorkbenchStore, reported: ProgramObservation, preview: InterventionPreview
) -> ProgramImage | ScriptEnvironment:
    if not preview.fingerprint:
        raise ConcurrencyConflictError(code="program_recheck_required")
    bindings = await repo.environment_bindings(preview.fingerprint)
    count = 0
    for binding in bindings:
        if not binding.held or not binding.verified:
            raise ConcurrencyConflictError(code="program_recheck_required")
        contract = ProgramContract.model_validate(binding.program_contract)
        program_environment(contract.environment, reported.image)
        evidence = binding.evidence
        if reported.image and (
            not evidence
            or verified_image(evidence) != reported.image
            or evidence.original_digest != binding.target_digest
            or evidence.environment != contract.environment.model_dump(mode="json")
            or evidence.state != "ready"
            or evidence.revision != evidence.verified_revision
            or evidence.fingerprint != preview.fingerprint
        ):
            raise ConcurrencyConflictError(code="program_recheck_required")
        count += 1
    if count != preview.versions:
        raise ConcurrencyConflictError(code="program_preview_changed")
    return reported.image or program_baseline()


async def verified_environment(
    repo: WorkbenchStore,
    grants: Sequence[EnvironmentAccess],
    reported: ProgramObservation,
    current: Review,
) -> ProgramImage | ScriptEnvironment | None:
    """A lift never runs a probe or the original program as the maintainer."""
    if current.preview.action not in ("reopen", "reopen_environment"):
        return None
    impact = current.preview.impact
    if not current.verified_contract or impact.calls or impact.unverified:
        raise ConcurrencyConflictError(code="program_recheck_required")
    if current.preview.action == "reopen_environment":
        return await _check_bindings(repo, reported, current.preview)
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
