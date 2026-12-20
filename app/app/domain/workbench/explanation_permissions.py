"""Only a missing explanation can be commissioned on the next open."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.domain.workbench.bounded_turn import PersonalOffer
from app.domain.workbench.formal_method_generated import Strict
from app.domain.workbench.program_assistance import (
    AssistanceApproval,
    AssistanceReceipt,
    Hash,
    Line,
)


class ExplanationApproval(AssistanceApproval):
    action: Literal["explain"]


class Allow(Strict):
    action: Literal["allow"]
    approval: ExplanationApproval


class Check(Strict):
    action: Literal["check"]
    operation_id: UUID | None


class Withdraw(Strict):
    action: Literal["withdraw"]
    operation_id: UUID


class Complete(Strict):
    action: Literal["complete"]
    operation_id: UUID
    revision: int = Field(strict=True, ge=1, le=2147483647)
    stamp: Hash


PermissionCommand = Annotated[
    Allow | Check | Complete | Withdraw, Field(discriminator="action")
]


class ExplanationPermission(Strict):
    draft_id: UUID
    operation_id: UUID
    revision: int
    stamp: Hash
    first_line: Line
    last_line: Line
    offer: PersonalOffer
    expires_at: AwareDatetime
    status: Literal["allowed", "expired", "changed", "withdrawn", "used"]
    receipt: AssistanceReceipt | None

    def approval(self) -> AssistanceApproval:
        return AssistanceApproval(
            operation_id=self.operation_id,
            basis=self.offer.basis,
            action="explain",
            revision=self.revision,
            stamp=self.stamp,
            first_line=self.first_line,
            last_line=self.last_line,
            include_interface=False,
            requirements="",
        )
