"""The default agent receives one budgeted task per approved request."""

from decimal import Decimal

from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.ledger import Ledger
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.bounded_turn import BoundedTurn
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.models import HandoverRequest
from app.domain.workbench.states import TASK_TERMINAL, TaskState


async def enqueue(repo, snapshot: BoundedTurn, metadata: dict):
    owner, sandbox = str(snapshot.owner), str(snapshot.sandbox)
    sid = await repo.create_session(
        owner_actor_id=owner,
        environment_id=None,
        sandbox_id=sandbox,
        project_root=None,
        agent_target=runtime.select().definition_id,
        kind="chat",
        origin=snapshot.origin,
    )
    task = await Ledger(repo).handover(
        HandoverRequest(
            idempotency_key=str(snapshot.request_id),
            session_id=sid,
            profile_id=snapshot.origin,
            original_input=metadata,
            budget_limit=Decimal(snapshot.quote["maximum"]),
            budget_currency=snapshot.quote["currency"],
        ),
        owner_actor_id=owner,
        snapshot=snapshot,
    )
    await repo.enqueue_command(
        session_id=sid,
        sandbox_id=sandbox,
        kind="task.drive",
        payload={"task_id": task["task_id"]},
    )
    return task["task_id"]


async def approved_quote(engine, owner, task, caller, snap: BoundedTurn, role):
    session = await engine.controlled_session(owner, task)
    if (
        caller != snap.origin
        or session["origin"] != snap.origin
        or str(session["sandbox_id"]) != str(snap.sandbox)
        or str(snap.owner) != owner
    ):
        raise CapabilityError("Unexpected instruction session")
    quote = await engine.at_rates([snap.quote]).account_quote(
        owner, session, "CNY", pin={**snap.quote, "source": "task"}, role=role
    )
    if (
        quote != snap.quote
        or Decimal(task["budget"]["limit"]) != Decimal(quote["maximum"])
        or task["budget"]["currency"] != quote["currency"]
    ):
        raise CapabilityError("Approved account or tariff changed")
    return {**quote, "caller": caller, "snapshot_digest": task["pack_digest"]}


async def executor_quote(svc, owner, *, pin=None):
    sandbox = await svc.repo.current_sandbox(owner, for_update=True)
    if not sandbox or not svc.instruction_service:
        raise CapabilityError("No approved execution account")
    engine = await svc.instruction_service(svc.formal_sources, owner)
    chosen = await engine.account_quote(
        owner, {"sandbox_id": sandbox["id"]}, "CNY", pin=pin, role=EXECUTOR
    )
    # Freeze the approved account even when it came from the role default.
    route = {**chosen, "model_source": "task"}
    if Decimal(route["maximum"]) <= 0:
        raise CapabilityError("Check the current tariff")
    account = engine.credentials[route["credential_id"]]
    return route, sandbox, account["connection_name"] or route["provider"]


def release_basis(origin, owner, target, request, material, route, sandbox):
    definition = runtime.select()
    return digest(
        [
            origin,
            str(owner),
            str(target),
            request.model_dump(mode="json"),
            material,
            str(sandbox["id"]),
            str(sandbox["provision_revision"]),
            definition.definition_id,
            definition.version,
            EXECUTOR.id,
            EXECUTOR.version,
            route,
        ]
    )


async def release_offer(svc, owner, origin, target, request, material, offer_type):
    route, sandbox, name = await executor_quote(svc, owner)
    basis = release_basis(origin, owner, target, request, material, route, sandbox)
    offer = offer_type(
        basis=basis,
        material=material,
        role="executor",
        version=EXECUTOR.version,
        connection=name,
        destination=route["base_url"] + "/responses",
        price_as_of=route["as_of"],
        payer="personal_external",
        **{k: route[k] for k in ("provider", "model", "currency", "maximum")},
    )
    return offer, route, sandbox


async def measured_turn(repo, task, snap):
    """Preserve pending charges even if the original task reached a terminal state."""
    attempts = await repo.list_attempts(str(task["id"]))
    if len(attempts) > 1:
        raise CapabilityError("Check original usage")
    attempt = attempts[0] if attempts else None
    refs = attempt["refs"] if attempt else {}
    bill = refs.get("instruction_usage")
    sent = bool(refs.get("instruction_request"))
    state = "processing" if attempt else "queued"
    if task["state"] in TASK_TERMINAL:
        state = "failed"
        if task["state"] == TaskState.SUCCEEDED and bill:
            state = "ready"
    if sent and not bill:
        state = "unconfirmed"
    return dict(
        operation_id=snap.request_id,
        task_id=task["id"],
        attempt_id=attempt["id"] if attempt else None,
        meter="measured" if bill else "pending" if sent else "not_called",
        state=state,
        estimated=bill["amount"] if bill else None,
        tokens=bill["tokens"] if bill else None,
        request_time=task["created_at"],
        revision=snap.request.revision,
        **{k: snap.quote[k] for k in ("currency", "maximum", "provider", "model")},
    ), refs
