"""Re-open a signed KnowBase read at its owner-visible work, without running it."""

from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.commission_view import task_location
from app.application.workbench.knowbase_method_read import parse_receipt
from app.domain.workbench.capabilities import CapabilityError, CapabilityOutcomeUnknown
from app.domain.workbench.errors import NotFound
from app.domain.workbench.material_uses import (
    MaterialUse,
    MaterialWithdrawal,
    MethodReceipt,
    RunUse,
    SignedUse,
)
from app.domain.workbench.states import TASK_TERMINAL


class MaterialSource(Protocol):
    async def use_item(
        self,
        token: str,
        grant_id: UUID,
        material_id: UUID,
        version_no: int,
        decision: MaterialWithdrawal | None = None,
    ) -> object: ...
    async def method_receipt(
        self, token: str, method_call_id: str
    ) -> object | None: ...
    async def revoke_method_read(
        self,
        token: str,
        grant_id: str,
        method_call_id: str,
        withdrawal: dict[str, str | int],
    ) -> object: ...


def _require(ok: bool) -> None:
    if not ok:
        raise NotFound("Material use unavailable")


def _withdrawn(
    receipt: SignedUse, grant_id: UUID, decision: MaterialWithdrawal
) -> None:
    if (
        receipt.grant_id != grant_id
        or receipt.state != "revoked"
        or receipt.withdrawal_id != decision.operation_id
        or receipt.preview_id != decision.preview_id
        or receipt.revision != decision.revision
    ):
        raise CapabilityOutcomeUnknown("Verify the original withdrawal receipt")


async def _method(
    repo: WorkbenchStore,
    owner: str,
    source: MaterialSource,
    token: str,
    grant_id: UUID,
    call_id: UUID,
) -> MethodReceipt:
    current = await source.method_receipt(token, str(call_id))
    if current is None:
        raise NotFound("Method read unavailable")
    receipt = parse_receipt(current)
    _require(receipt.grant_id == grant_id and receipt.method_call_id == call_id)
    tid = str(receipt.read.task_id)
    calls = await repo.list_task_calls(owner, tid)
    nodes = {
        str(c["id"]) for c in calls if c["kind"] == "method" and c["origin"] == "method"
    }
    _require(all(str(p.call_id) in nodes for p in receipt.read.path))
    return receipt


async def withdraw_method(
    repo: WorkbenchStore,
    owner: str,
    source: MaterialSource,
    token: str,
    grant_id: UUID,
    call_id: UUID,
    decision: MaterialWithdrawal,
) -> MethodReceipt:
    # A managed trial may be reached on its own approval card, never via the
    # personal commission locator. Require its original actor and method path.
    before = await _method(repo, owner, source, token, grant_id, call_id)
    task = await repo.get_task(str(before.read.task_id), owner_actor_id=owner)
    if before.withdrawal_id == decision.operation_id:
        _withdrawn(before, grant_id, decision)
        return before
    if task["state"] in TASK_TERMINAL or task["cancel_requested_at"]:
        raise CapabilityError("The original task is read-only")
    receipt = parse_receipt(
        await source.revoke_method_read(
            token, str(grant_id), str(call_id), decision.model_dump(mode="json")
        )
    )
    _withdrawn(receipt, grant_id, decision)
    if receipt.read != before.read or receipt.sha256 != before.sha256:
        raise CapabilityOutcomeUnknown("Method receipt changed")
    return receipt


async def _run(
    source: MaterialSource,
    token: str,
    grant_id: UUID,
    material_id: UUID,
    version: int,
    decision: MaterialWithdrawal | None = None,
) -> RunUse:
    raw = await source.use_item(token, grant_id, material_id, version, decision)
    try:
        receipt = RunUse.model_validate(raw)
    except ValidationError as exc:
        raise CapabilityOutcomeUnknown("Check the original material use") from exc
    if (receipt.grant_id, receipt.material_id, receipt.version_no) != (
        grant_id,
        material_id,
        version,
    ):
        raise CapabilityOutcomeUnknown("Material receipt changed")
    return receipt


async def _session(repo: WorkbenchStore, owner: str, receipt: RunUse) -> MaterialUse:
    sid = await repo.material_session(owner, receipt.reference)
    if not sid:
        raise NotFound("Session unavailable")
    row = await repo.get_session(sid, owner_actor_id=owner, visible_only=True)
    _require(not row["archived_at"] and row["knowbase_session_id"] == receipt.reference)
    if row["project_id"]:
        project = await repo.get_project(str(row["project_id"]), owner_actor_id=owner)
        _require(not project["archived_at"])
    _require(row["kind"] in {"chat", "work"})
    return MaterialUse(
        kind=row["kind"],
        project_id=row["project_id"],
        session_id=UUID(sid),
        task_id=None,
        commission_id=None,
        closed=False,
        receipt=receipt,
    )


async def material_use(
    repo: WorkbenchStore,
    owner: str,
    source: MaterialSource,
    token: str,
    grant_id: UUID,
    material_id: UUID,
    version: int,
    call_id: UUID | None = None,
) -> MaterialUse:
    receipt: RunUse | MethodReceipt
    if call_id:
        receipt = await _method(repo, owner, source, token, grant_id, call_id)
        _require(
            receipt.read.material_id == material_id
            and receipt.read.version_no == version
        )
        tid = str(receipt.read.task_id)
    else:
        receipt = await _run(source, token, grant_id, material_id, version)
        if receipt.process == "session":
            return await _session(repo, owner, receipt)
        tid = await repo.signed_material_task(
            owner, receipt.reference, str(grant_id), str(material_id), version
        )
        if tid is None:
            raise NotFound("Commission unavailable")
    location = await task_location(repo, owner, tid)
    _require(location["kind"] == "expert" and bool(location["commission_id"]))
    task = await repo.get_task(tid, owner_actor_id=owner)
    return MaterialUse.model_validate(
        {
            **{k: v for k, v in location.items() if k != "actor_id"},
            "closed": task["state"] in TASK_TERMINAL
            or bool(task["cancel_requested_at"]),
            "receipt": receipt,
        }
    )


async def withdraw_item(
    repo: WorkbenchStore,
    owner: str,
    source: MaterialSource,
    token: str,
    grant_id: UUID,
    material_id: UUID,
    version: int,
    decision: MaterialWithdrawal,
) -> RunUse:
    use = await material_use(repo, owner, source, token, grant_id, material_id, version)
    current = use.receipt
    if not isinstance(current, RunUse):
        raise NotFound("Invalid material use")
    if current.withdrawal_id == decision.operation_id:
        _withdrawn(current, grant_id, decision)
        return current
    if use.closed:
        raise CapabilityError("The original commission is read-only")
    result = await _run(source, token, grant_id, material_id, version, decision)
    _withdrawn(result, grant_id, decision)
    if result.reference != current.reference or result.process != current.process:
        raise CapabilityOutcomeUnknown("Material use changed")
    return result
