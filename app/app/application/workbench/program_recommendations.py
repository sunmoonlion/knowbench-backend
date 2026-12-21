"""A maintainer's suggestion for future choices never grants access or runs code."""

from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_controls import (
    ProgramTarget,
    Recommendation,
    RecommendationReceipt,
    recommendation_basis,
)


async def receipt(repo, owner, operation):
    async with repo.transaction():
        row = await repo.recommendation_receipt(owner, operation)
        if not row:
            raise NotFound("Program recommendation not found")
        return RecommendationReceipt.model_validate(row)


async def change(repo, owner, command: Recommendation):
    async with repo.transaction():
        previous = await repo.recommendation_receipt(
            owner, command.operation_id, lock=True
        )
        if previous:
            if any(previous[k] != v for k, v in command.model_dump().items()):
                raise IdempotencyConflict(
                    "This operation belongs to another recommendation"
                )
            return RecommendationReceipt.model_validate(previous)

        target = ProgramTarget(
            **command.model_dump(include=set(ProgramTarget.model_fields))
        )
        # Registration and selecting a different revision share a program lock.
        # Read the selected row under the same lock used against withdrawal.
        await repo.lock_direct_source(owner, target.source_id)
        row = await repo.program_control(owner, target)
        current = await repo.recommendation_head(owner, target)
        if (
            row.state != "active"
            or not row.verified
            or not row.program_contract
            or current.recommended == command.recommend
            or command.basis
            != recommendation_basis(
                owner, target, current.head, row.control_revision, current.generation
            )
        ):
            raise StaleStateVersion(
                "Review the current recommendation and program status"
            )
        result = await repo.append_recommendation(
            owner, command, current.generation + 1
        )
        return RecommendationReceipt.model_validate(result)
