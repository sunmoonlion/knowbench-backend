"""KnowService requests one bounded interactor turn using the customer's approval."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.bounded_turns import approved_quote, enqueue
from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.instruction_models import InstructionModels
from app.domain.service_answer import Accept, Answer, Evidence, Price
from app.domain.workbench.ai_roles import INTERACTOR
from app.domain.workbench.bounded_turn import SERVICE_ANSWER
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.domain.workbench.service_answer import ServiceAnswer
from app.domain.workbench.states import TASK_TERMINAL, TaskState

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.instruction_requests import InstructionRequests


async def review(
    svc: Capabilities, owner: str, question_hash: str
) -> tuple[Price, dict[str, Any], dict[str, Any]]:
    factory = svc.instruction_service
    sandbox = await svc.repo.current_sandbox(owner, for_update=True)
    if not factory or not sandbox:
        raise CapabilityError("No service model is available")
    session = {"sandbox_id": sandbox["id"]}
    engine = await factory(svc.formal_sources, owner)
    prefs = await svc.repo.get_prefs(owner)
    pin = InstructionModels().select(
        INTERACTOR,
        engine.credentials,
        engine.account_options(owner, session, "CNY"),
        engine.is_default,
        prefs["role_bindings"].get(INTERACTOR.id),
        {},
        None,
    )
    if not pin:
        raise CapabilityError("Check the interactor connection")
    # Approval is for this specific account, even if it was the inherited default.
    quote = await engine.account_quote(
        owner, session, "CNY", pin={**pin, "source": "task"}, role=INTERACTOR
    )
    if Decimal(quote["maximum"]) <= 0:
        raise CapabilityError("A verified upper bound is required")
    definition = runtime.select()
    basis = digest(
        [
            SERVICE_ANSWER,
            question_hash,
            owner,
            str(sandbox["id"]),
            definition.definition_id,
            definition.version,
            INTERACTOR.id,
            pin,
            quote,
        ]
    )
    price = Price(
        account=UUID(owner),
        basis=basis,
        role="interactor",
        version=INTERACTOR.version,
        connection=pin["connection_name"],
        provider=quote["provider"],
        model=quote["model"],
        destination=quote["base_url"] + "/responses",
        maximum=quote["maximum"],
        currency=quote["currency"],
        as_of=quote["as_of"],
        payer="personal_external",
    )
    return price, quote, sandbox


async def approved_job(
    engine: InstructionRequests, owner: str, task: dict[str, Any], caller: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    snap = ServiceAnswer.load(task)
    return await approved_quote(
        engine, owner, task, caller, snap, INTERACTOR
    ), snap.job()


async def original(
    repo: WorkbenchStore, owner: str, message: UUID
) -> dict[str, Any] | None:
    return await repo.find_task_by_idempotency(
        tenant="default",
        owner_actor_id=owner,
        profile_id=SERVICE_ANSWER,
        idempotency_key=str(message),
    )


async def accept(svc: Capabilities, owner: str, body: Accept) -> Answer:
    repo = svc.repo
    async with repo.transaction():
        # Serialize on the owner's sandbox, including simultaneous submissions.
        await repo.current_sandbox(owner, for_update=True)
        message = body.question.target.message
        prior = await original(repo, owner, message)
        if prior:
            if ServiceAnswer.load(prior).request != body:
                raise IdempotencyConflict("Question already bound")
            return await receipt(repo, owner, message, body.operation)
        price, quote, sandbox = await review(svc, owner, body.question.fingerprint())
        if price.basis != body.basis:
            raise CapabilityError("Review this question and price again")
        await enqueue(
            repo,
            ServiceAnswer(
                owner=UUID(owner), request=body, sandbox=sandbox["id"], quote=quote
            ),
            {
                "question_hash": body.question.fingerprint(),
                "operation": str(body.operation),
            },
        )
        return await receipt(repo, owner, message, body.operation)


async def receipt(
    repo: WorkbenchStore, owner: str, message: UUID, operation: UUID
) -> Answer:
    task = await original(repo, owner, message)
    if not task:
        raise NotFound("No matching service answer")
    snap = ServiceAnswer.load(task)
    if snap.request.operation != operation:
        raise NotFound("No matching service answer")
    attempts = await repo.list_attempts(str(task["id"]))
    if len(attempts) > 1:
        raise CapabilityError("Ambiguous service answer usage")
    refs = attempts[0]["refs"] if attempts else {}
    bill = refs.get("instruction_usage")
    finished = task["state"] in TASK_TERMINAL
    state = "failed" if finished else "pending"
    meter = (
        "not_called" if finished and not refs.get("instruction_request") else "pending"
    )
    suggestion = source = evidence = None
    if bill:
        meter = "measured"
        evidence = Evidence(
            attempt=attempts[0]["id"],
            receipt=digest(bill),
            tokens=bill["tokens"],
            estimated=bill["amount"],
            reported_model=bill.get("model"),
        )
        if task["state"] == TaskState.SUCCEEDED:
            suggestion, source = snap.suggestion(refs["formal_result"]["outputs"])
            state = "answered"
    return Answer(
        target=snap.request.question.target,
        operation=operation,
        basis=snap.request.basis,
        task=task["id"],
        state=state,
        meter=meter,
        evidence=evidence,
        suggestion=suggestion,
        source=source,
    )
