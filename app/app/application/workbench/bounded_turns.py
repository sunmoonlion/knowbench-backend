"""The default agent receives one budgeted task per approved request."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.ledger import Ledger
from app.domain.personal_turn import PersonalOffer
from app.domain.workbench.ai_roles import EXECUTOR, Role
from app.domain.workbench.bounded_turn import BoundedTurn
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.models import HandoverRequest
from app.domain.workbench.states import TASK_TERMINAL, TaskState

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.instruction_requests import InstructionRequests
    from app.domain.workbench.library_organization import OrganizationTurn
    from app.domain.workbench.program_assistance import AssistanceRequest, ProgramTurn
    from app.domain.workbench.skill_suggestions import SuggestionRequest, SuggestionTurn
    from app.domain.workbench.wording_turn import WordingTurn


async def enqueue(repo: WorkbenchStore, snapshot: BoundedTurn, metadata: dict) -> str:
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


async def approved_quote(
    engine: InstructionRequests,
    owner: str,
    task: dict[str, Any],
    caller: str,
    snap: BoundedTurn,
    role: Role,
) -> dict[str, Any]:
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


async def executor_quote(
    svc: Capabilities, owner: str, *, pin: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any], str]:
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


def release_basis(
    origin: str,
    owner: str,
    target: str | UUID,
    request: AssistanceRequest | SuggestionRequest,
    material: dict[str, str] | dict[int, str],
    route: dict[str, Any],
    sandbox: dict[str, Any],
) -> str:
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


def executor_terms(route: dict[str, Any], name: str, basis: str) -> dict[str, Any]:
    return dict(
        basis=basis,
        role="executor",
        version=EXECUTOR.version,
        connection=name,
        destination=route["base_url"] + "/responses",
        price_as_of=route["as_of"],
        payer="personal_external",
        **{k: route[k] for k in ("provider", "model", "currency", "maximum")},
    )


async def release_offer[Offer: PersonalOffer](
    svc: Capabilities,
    owner: str,
    origin: str,
    target: str | UUID,
    request: AssistanceRequest | SuggestionRequest,
    material: dict[str, str] | dict[int, str],
    offer_type: type[Offer],
) -> tuple[Offer, dict[str, Any], dict[str, Any]]:
    route, sandbox, name = await executor_quote(svc, owner)
    basis = release_basis(origin, owner, target, request, material, route, sandbox)
    offer = offer_type.model_validate(
        dict(material=material, **executor_terms(route, name, basis))
    )
    return offer, route, sandbox


async def measured_turn(
    repo: WorkbenchStore,
    task: dict[str, Any],
    snap: ProgramTurn | SuggestionTurn | WordingTurn | OrganizationTurn,
) -> tuple[dict[str, Any], dict[str, Any]]:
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
