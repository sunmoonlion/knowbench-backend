"""Bind one default-agent task to a KnowBase operation, never to a project."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.bounded_turns import (
    approved_quote,
    enqueue,
    executor_quote,
    executor_terms,
    measured_turn,
)
from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.usage_origin import organization_bill
from app.domain.organization_delivery import (
    ORGANIZE,
    Account,
    Offer,
    Order,
    Quote,
    Release,
    Result,
)
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.domain.workbench.instruction_requests import instruction_usage_cost
from app.domain.workbench.library_organization import OrganizationTurn
from app.domain.workbench.pricing import Usage

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.instruction_requests import InstructionRequests


def _basis(
    owner: str,
    account: Account,
    sandbox: Mapping[str, object],
    route: Mapping[str, object],
    name: str,
) -> str:
    agent = runtime.select()
    return digest(
        [
            ORGANIZE,
            owner,
            account.model_dump(),
            str(sandbox["id"]),
            str(sandbox["provision_revision"]),
            agent.definition_id,
            agent.version,
            EXECUTOR.id,
            EXECUTOR.version,
            route,
            name,
        ]
    )


async def _owner(repo: WorkbenchStore, account: Account) -> str:
    owner = await repo.organization_owner(account)
    if not owner:
        raise CapabilityError("Check the library owner")
    return owner


async def review(svc: Capabilities, query: Quote) -> Offer:
    owner = await _owner(svc.repo, query.account)
    route, sandbox, name = await executor_quote(svc, owner)
    basis = _basis(owner, query.account, sandbox, route, name)
    # The price preview uses the selected characters and output allowance. The
    # reservation also covers the host prompt, tokenization and input categories.
    estimate = route["maximum"]
    if query.characters is not None:
        usage = Usage(
            input=min(query.characters, route["context_tokens"]),
            output=route["output_tokens"],
        )
        estimate = str(instruction_usage_cost(route, route, usage))
    return Offer(estimate=estimate, **executor_terms(route, name, basis))


async def _result(repo: WorkbenchStore, task: dict[str, Any]) -> Result:
    snap = OrganizationTurn.load(task)
    record, refs = await measured_turn(repo, task, snap)
    candidates = None
    if record["state"] == "ready":
        proof = refs["formal_result"]
        if digest(proof["outputs"]) != proof["outputs_digest"]:
            raise CapabilityError("Check the original organization result")
        candidates = snap.validate_output(proof["outputs"])
    if record["meter"] == "measured":
        bill = await organization_bill(repo, str(snap.owner), record["attempt_id"])
        if bill and bill.operation == snap.request_id:
            record["billing_reference"] = bill.receipt.reference
    return Result(**record, approval=snap.request.approval, candidates=candidates)


async def receipt(repo: WorkbenchStore, operation: UUID) -> Result:
    task = await repo.organization_task(operation)
    if not task:
        raise NotFound("No matching library operation")
    return await _result(repo, task)


async def accept(svc: Capabilities, order: Order) -> Result:
    repo = svc.repo
    async with repo.transaction():
        owner = await _owner(repo, order.account)
        await repo.current_sandbox(owner, for_update=True)
        task = await repo.organization_task(order.operation_id)
        if task:
            if OrganizationTurn.load(task).request != order:
                raise IdempotencyConflict("Original library order changed")
            return await _result(repo, task)
        route, sandbox, name = await executor_quote(svc, owner)
        if order.basis != _basis(owner, order.account, sandbox, route, name) or Decimal(
            order.ceiling
        ) < Decimal(route["maximum"]):
            raise CapabilityError("Review this model and price again")
        snap = OrganizationTurn(
            owner=UUID(owner), request=order, sandbox=sandbox["id"], quote=route
        )
        task_id = await enqueue(repo, snap, {"operation": str(order.operation_id)})
        return await _result(repo, await repo.get_task(task_id, owner_actor_id=owner))


async def approved_job(
    engine: InstructionRequests, owner: str, task: dict[str, Any], caller: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    snap = OrganizationTurn.load(task)
    quote = await approved_quote(engine, owner, task, caller, snap, EXECUTOR)
    if (
        not engine.read_excerpt
        or await _owner(engine.repo, snap.request.account) != owner
    ):
        raise CapabilityError("Library release unavailable")
    sandbox = await engine.repo.current_sandbox(owner, for_update=True)
    name = (
        engine.credentials[quote["credential_id"]]["connection_name"]
        or quote["provider"]
    )
    if (
        not sandbox
        or _basis(owner, snap.request.account, sandbox, snap.quote, name)
        != snap.request.basis
    ):
        raise CapabilityError("Review the original executor")
    released = await engine.read_excerpt(
        Release(purpose="library-organize", task_id=task["id"], order=snap.request)
    )
    return quote, snap.job(released)
