"""Read-only program admission history. No task lookup may start or settle a run."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import UUID

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import NotFound
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodValidationRequest,
    FormalMethodValidationResult,
)
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    ProgramTrialPage,
    ProgramTrialRecord,
)

if TYPE_CHECKING:
    from app.application.workbench.formal_methods import FormalMethods


class _Scope(TypedDict):
    owner_subject: str
    request_id: UUID
    method_id: UUID
    workdraft_id: UUID


def _record(row: Mapping[str, Any], scope: _Scope) -> ProgramTrialRecord:
    request = FormalMethodValidationRequest.model_validate(row["request"])
    outcome = FormalMethodValidationResult.model_validate(row["result"])
    source = request.draft.source
    if (
        source is None
        or source.kind != "registered_script"
        or request.dependencies
        or request.run_id != row["run_id"]
        or outcome.run_id != request.run_id
        or row["request_digest"] != digest(row["request"])
        or any(getattr(request, k) != v for k, v in scope.items())
    ):
        raise ValueError("Unrelated program check")
    trial = None
    if row["trial"] is not None:
        trial = FormalMethodExecutionRequest.model_validate(row["trial"])
        if (
            trial.admission_request() != request
            or trial.fingerprint().removeprefix("sha256:") != row["trial_digest"]
        ):
            raise ValueError("Program trial differs from admission")
    return ProgramTrialRecord(
        submitted_at=row["created_at"],
        revision=request.revision,
        source_id=UUID(source.source),
        version=int(source.version),
        source_digest=source.fingerprint(),
        definition_digest=request.draft.definition.digest(),
        callers=request.draft.allowed_callers,
        validation=outcome,
        suite=trial.execution.suite.reference() if trial else None,
        request_digest=("sha256:" + row["trial_digest"]) if trial else None,
    )


async def program_checks(
    service: FormalMethods,
    subject: str,
    request_id: UUID,
    method_id: UUID,
    workdraft_id: UUID,
    after: UUID | None,
) -> dict[str, Any]:
    async with service.repo.transaction():
        actor = await service._owner(subject)
        rows = await service.repo.program_checks(
            actor, subject, request_id, method_id, workdraft_id, after
        )
    if after and not rows:
        raise NotFound("Program check page not found")
    scope = _Scope(
        owner_subject=subject,
        request_id=request_id,
        method_id=method_id,
        workdraft_id=workdraft_id,
    )
    try:
        records = tuple(_record(row, scope) for row in rows[:8])
        return ProgramTrialPage(
            **scope,
            rows=records,
            after=records[-1].validation.run_id if len(rows) > 8 else None,
        ).model_dump(mode="json")
    except ValueError as exc:
        raise CapabilityError("Review the original program evidence") from exc
