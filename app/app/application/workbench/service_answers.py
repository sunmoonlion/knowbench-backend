"""KnowService requests one bounded interactor turn using the customer's approval."""

from decimal import Decimal
from uuid import UUID

from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.instruction_models import InstructionModels
from app.application.workbench.ledger import Ledger
from app.domain.service_answer import Accept, Answer, Evidence, Price
from app.domain.workbench.ai_roles import INTERACTOR
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.domain.workbench.models import HandoverRequest
from app.domain.workbench.service_answer import SERVICE_ANSWER, ServiceAnswer
from app.domain.workbench.states import TASK_TERMINAL, TaskState


async def review(svc, owner, question_hash):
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


async def approved_job(engine, owner, task, caller):
    snap = ServiceAnswer.load(task)
    session = await engine.controlled_session(owner, task)
    if (
        caller != SERVICE_ANSWER
        or session["origin"] != SERVICE_ANSWER
        or str(session["sandbox_id"]) != str(snap.sandbox)
        or str(snap.owner) != owner
    ):
        raise CapabilityError("Wrong service session")
    quote = await engine.at_rates([snap.quote]).account_quote(
        owner, session, "CNY", pin={**snap.quote, "source": "task"}, role=INTERACTOR
    )
    if quote != snap.quote or Decimal(task["budget"]["limit"]) != Decimal(
        quote["maximum"]
    ):
        raise CapabilityError("Service answer account or tariff changed")
    return {
        **quote,
        "caller": caller,
        "snapshot_digest": task["pack_digest"],
    }, snap.job()


async def original(repo, owner, message):
    return await repo.find_task_by_idempotency(
        tenant="default",
        owner_actor_id=owner,
        profile_id=SERVICE_ANSWER,
        idempotency_key=str(message),
    )


async def accept(svc, owner, body: Accept):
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
        sid = await repo.create_session(
            owner_actor_id=owner,
            environment_id=None,
            sandbox_id=str(sandbox["id"]),
            project_root=None,
            agent_target=runtime.select().definition_id,
            kind="chat",
            origin=SERVICE_ANSWER,
        )
        made = await Ledger(repo).handover(
            HandoverRequest(
                idempotency_key=str(message),
                session_id=sid,
                profile_id=SERVICE_ANSWER,
                original_input={
                    "question_hash": body.question.fingerprint(),
                    "operation": str(body.operation),
                },
                budget_limit=Decimal(price.maximum),
                budget_currency=price.currency,
            ),
            owner_actor_id=owner,
            snapshot=ServiceAnswer(
                owner=UUID(owner), request=body, sandbox=sandbox["id"], quote=quote
            ),
        )
        await repo.enqueue_command(
            session_id=sid,
            sandbox_id=str(sandbox["id"]),
            kind="task.drive",
            payload={"task_id": made["task_id"]},
        )
        return await receipt(repo, owner, message, body.operation)


async def receipt(repo, owner, message, operation):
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
