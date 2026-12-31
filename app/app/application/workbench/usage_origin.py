"""Resolve one owner's confirmed charge to a visible conversation, trial or organization request."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.execution_evidence import (
    ExecutionEvidence,
    execution_evidence,
)
from app.application.workbench.script_usage import meter_matches
from app.domain.workbench.billing_receipt import BillingReceipt, verified_receipt
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_drafts import DraftTarget, ProgramSource
from app.domain.workbench.source_tasks import trial_target


class ConversationOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt: BillingReceipt
    session_id: UUID
    project_id: UUID | None
    kind: Literal["chat", "work", "expert"]
    archived: bool
    task_id: UUID | None
    attempt_id: UUID | None
    step: str | None
    execution: ExecutionEvidence | None


class TrialOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["program-trial"] = "program-trial"
    receipt: BillingReceipt
    trial_id: UUID
    target: ProgramTarget | DraftTarget


class OrganizationOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["library-organize"] = "library-organize"
    receipt: BillingReceipt
    operation: UUID


async def organization_bill(
    repo: WorkbenchStore, owner: str, reference: UUID
) -> OrganizationOrigin | None:
    row = await repo.organization_meter(owner, reference)
    if row and (proof := verified_receipt(row)):
        return OrganizationOrigin(receipt=proof, operation=row["operation"])
    return None


UsageOrigin = ConversationOrigin | TrialOrigin | OrganizationOrigin
_SOURCE = TypeAdapter(ProgramSource)


async def _trial_origin(
    repo: WorkbenchStore, owner: str, reference: UUID
) -> TrialOrigin:
    # A trial has no user-facing session. Never lift the conversation visibility
    # filter or return the snapshot, inputs or outputs through a billing link.
    rows = await repo.script_meters(owner, [reference])
    if len(rows) != 1 or not meter_matches(rows[0]):
        raise NotFound("Usage receipt not found")
    row = rows[0]
    receipt = verified_receipt(row)
    if (
        not receipt
        or receipt.reference != reference
        or row["fact"].get("source") != "knowbench"
    ):
        raise NotFound("Usage receipt not found")
    # Use the authorized resource projection. The general workspace reader
    # correctly rejects trial tasks, even for their owner.
    item = await repo.usage_evidence(owner, reference)
    if (
        item["scene"] != "trial"
        or item["resource"] != "program"
        or not item["trial_id"]
        or any(item[k] != row[k] for k in ("task_id", "session_id", "attempt_id"))
    ):
        raise NotFound("Usage receipt not found")
    try:
        target = trial_target(_SOURCE.validate_python(item["src"]))
        trial = UUID(str(item["trial_id"]))
    except (ValidationError, ValueError) as exc:
        raise NotFound("Usage receipt not found") from exc
    authorized, _ = await repo.program_trial(owner, target, trial_id=trial)
    if authorized != str(row["task_id"]):
        raise NotFound("Usage receipt not found")
    return TrialOrigin(receipt=receipt, target=target, trial_id=trial)


async def usage_origin(repo: WorkbenchStore, owner: str, reference: str) -> UsageOrigin:
    rows = await repo.usage_origins(owner, reference=reference)
    if not rows:
        ref = UUID(reference)
        return await organization_bill(repo, owner, ref) or await _trial_origin(
            repo, owner, ref
        )
    if len(rows) != 1 or not (receipt := verified_receipt(rows[0])):
        raise NotFound("Usage receipt not found")
    row = rows[0]
    fact = row["fact"]
    session = fact["session"]
    stamp = await repo.browser_event_scope(session, owner_actor_id=owner)
    original = await repo.get_session(session, owner_actor_id=owner, visible_only=True)
    execution = None
    if row["opening"]:
        execution = await execution_evidence(repo, session, str(row["opening"]), owner)
        if receipt not in execution.receipts:
            execution = None
    if stamp != await repo.browser_event_scope(session, owner_actor_id=owner):
        raise StaleStateVersion("Conversation access changed")
    return ConversationOrigin(
        receipt=receipt,
        session_id=session,
        project_id=fact["project"],
        kind=original["kind"],
        archived=row["archived"],
        task_id=fact["task"],
        attempt_id=fact["attempt"],
        step=fact["step"],
        execution=execution,
    )
