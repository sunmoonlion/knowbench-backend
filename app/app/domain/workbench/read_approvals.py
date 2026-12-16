"""Owner-only receipts for ending one previously approved reusable read."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime

from app.domain.workbench.capabilities import Strict
from app.domain.workbench.capability_contract import ApprovalResource
from app.domain.workbench.resource_permissions import Key


class ReadWithdrawal(Strict):
    operation_id: UUID
    revision: Key


class ReadImpact(Strict):
    succeeded: int
    pending: int
    in_flight: int
    unknown: int
    failed: int
    independent: int


class ReadWithdrawalReceipt(ReadWithdrawal):
    approval_id: UUID
    withdrawn_at: AwareDatetime


class ReadApproval(Strict):
    approval_id: UUID
    session_id: UUID
    task_id: UUID | None
    revision: Key
    expires_at: AwareDatetime
    state: Literal["approved", "expired", "withdrawn", "unconfirmed"]
    operation: str
    resources: list[ApprovalResource]
    impact: ReadImpact | None
    receipt: ReadWithdrawalReceipt | None
