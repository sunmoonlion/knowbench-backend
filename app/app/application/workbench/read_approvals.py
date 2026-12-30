"""Revoke exactly one approval. Never infer the target from resource equality."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


from datetime import UTC, datetime

from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.read_approvals import (
    ReadApproval,
    ReadWithdrawal,
    ReadWithdrawalReceipt,
)


def _revision(grant):
    if not (
        grant.get("read_scope_key")
        and grant.get("read_scope_until")
        and grant["interaction_id"]
    ):
        raise NotFound("No reusable read approval")
    return digest(
        [
            grant["id"],
            grant["session_id"],
            grant["interaction_id"],
            grant["digest"],
            grant["read_scope_key"],
            grant["read_scope_until"].astimezone(UTC).isoformat(),
        ]
    )


def _receipt(grant):
    if grant.get("read_withdrawal_id") and grant["read_revoked_at"]:
        return ReadWithdrawalReceipt(
            operation_id=grant["read_withdrawal_id"],
            approval_id=grant["id"],
            revision=_revision(grant),
            withdrawn_at=grant["read_revoked_at"],
        )
    return None


async def _owned(repo, owner, approval_id):
    grant = await repo.capability_call(owner, approval_id)
    await repo.get_session(grant["session_id"], owner_actor_id=owner)
    if grant["task_id"]:
        await repo.get_task(grant["task_id"], owner_actor_id=owner)
    _revision(grant)
    return grant


async def read_approval(repo, owner, approval_id):
    grant = await _owned(repo, owner, approval_id)
    op = grant["detail"]["operation"]
    state = "unconfirmed"
    if grant["read_revoked_at"]:
        state = "withdrawn"
    elif grant["read_scope_until"] <= datetime.now(UTC):
        state = "expired"
    elif grant["status"] == "succeeded":
        state = "approved"
    return ReadApproval(
        approval_id=approval_id,
        session_id=grant["session_id"],
        task_id=grant["task_id"],
        revision=_revision(grant),
        expires_at=grant["read_scope_until"],
        state=state,
        operation=op["operation"],
        resources=op["resources"],
        impact=await repo.read_approval_impact(owner, grant),
        receipt=_receipt(grant),
    )


async def read_withdrawal(repo, owner, approval_id, operation_id):
    receipt = _receipt(await _owned(repo, owner, approval_id))
    if receipt is None or str(receipt.operation_id) != str(operation_id):
        raise NotFound("No withdrawal for this approval")
    return receipt


async def withdraw_read(
    svc: Capabilities, owner: str, approval_id: str, body: ReadWithdrawal
) -> ReadWithdrawalReceipt:
    repo = svc.repo
    peek = await _owned(repo, owner, approval_id)
    async with repo.transaction():
        await svc.scope.lock_call(owner, peek)
        grant = await repo.capability_call(owner, approval_id, lock=True)
        if (
            grant["session_id"] != peek["session_id"]
            or _revision(grant) != body.revision
        ):
            raise StaleStateVersion("Read approval changed")
        receipt = _receipt(grant)
        if receipt:
            if receipt.operation_id != body.operation_id:
                raise IdempotencyConflict("Read approval already withdrawn")
            return receipt
        if not await repo.withdraw_read_approval(owner, grant, str(body.operation_id)):
            raise StaleStateVersion("Read approval expired or changed")
        result = _receipt(await repo.capability_call(owner, approval_id))
        if result is None:
            raise StaleStateVersion("Read approval changed")
        return result
