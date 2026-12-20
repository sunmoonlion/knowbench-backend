"""The default agent receives one budgeted task per approved request."""

from decimal import Decimal

from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.ledger import Ledger
from app.domain.workbench.bounded_turn import BoundedTurn
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.models import HandoverRequest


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
