"""Resolve just the model duties in a fixed graph. Never supply keys to a preview."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.reviewer_choices import ReviewRequirement
from app.domain.workbench.ai_roles import EXECUTOR, REVIEWER, Role
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.ordinary_expert import TaskModel
from app.domain.workbench.review_routes import RouteKey

if TYPE_CHECKING:
    from app.application.workbench.find_expert import FindExpertService
    from app.application.workbench.instruction_requests import InstructionRequests
    from app.domain.workbench.formal_method_generated import FormalMethodDefinition
    from app.domain.workbench.formal_method_plan_generated import ExpandedPlan


async def retain_rates(
    repo: WorkbenchStore, owner: str | UUID, quotes: Iterable[dict[str, Any]]
) -> None:
    # Keep only the server-approved rate and policy hash. No key, destination
    # or account label is copied into the shared price evidence.
    for quote in quotes:
        await repo.record_instruction_rate(
            str(owner),
            digest(quote),
            {k: quote[k] for k in ("provider", "model", "currency", "as_of", "rates")},
        )


def matches(option: dict[str, Any], selection: dict[str, Any]) -> bool:
    return (option["credential_id"], option["model"]) == (
        selection["credential_id"],
        selection["model"],
    ) and ("provider" not in selection or option["provider"] == selection["provider"])


@dataclass
class InstructionModels:
    rows: list[dict[str, Any]] = field(default_factory=list)
    pins: dict[str, dict[str, Any]] = field(default_factory=dict)
    quotes: dict[str, dict[str, Any]] = field(default_factory=dict)

    def select(
        self,
        role: Role,
        credentials: dict[str, dict[str, Any]],
        quotes: list[dict[str, Any]],
        default: Callable[[dict[str, Any]], bool],
        preference: dict[str, Any] | None,
        selections: dict[str, dict[str, Any]],
        frozen: dict[str, dict[str, Any]] | None,
        *,
        gap: str | None = None,
    ) -> dict[str, Any] | None:
        # The browser can only identify a credential and model. Provider, duty,
        # version, destination and price always come from the current catalog.
        choices = []
        for q in quotes:
            c = credentials[q["credential_id"]]
            choices.append(
                {
                    **{
                        k: q[k]
                        for k in (
                            "credential_id",
                            "provider",
                            "model",
                            "maximum",
                            "currency",
                        )
                    },
                    "destination": q["base_url"] + "/responses",
                    "price_as_of": q["as_of"],
                    "family": q.get("family"),
                    "connection_name": c["connection_name"] or c["provider"],
                    "revision": c["revision"],
                }
            )
        inherited = (
            [q for q in choices if matches(q, preference)]
            if preference
            else [q for q in choices if default(q)]
        )
        inherited = inherited[0] if len(inherited) == 1 else None
        source = "personal" if preference else "default"
        explicit = selections.get(role.id)
        if frozen is not None:
            explicit = frozen.get(role.id)
            if not explicit:
                raise CapabilityError("No model approved for this duty")
            source = explicit["source"]
        elif explicit:
            source = "task"
        candidates = [q for q in choices if matches(q, explicit)] if explicit else []
        selected = (
            (candidates[0] if len(candidates) == 1 else None) if explicit else inherited
        )
        reason = None
        if not selected:
            reason = gap or (
                "unavailable"
                if preference or explicit or not choices
                else "account_required"
            )
        self.rows.append(
            dict(
                role=role.id,
                role_version=role.version,
                options=choices,
                inherited=inherited,
                inherited_source="personal" if preference else "default",
                source=source,
                selected=selected,
                issue=reason,
            )
        )
        if not selected:
            if frozen is not None:
                raise CapabilityError(
                    "The confirmed model or reviewer is no longer eligible"
                )
            return None
        pin = TaskModel.model_validate(
            {
                **{
                    k: selected[k]
                    for k in (
                        "provider",
                        "model",
                        "credential_id",
                        "revision",
                        "connection_name",
                    )
                },
                "role_version": role.version,
                "source": source,
            }
        ).model_dump(mode="json")
        if frozen is not None and pin != explicit:
            raise CapabilityError("Approved instruction binding changed")
        self.pins[role.id] = pin
        return pin

    def route(self, reviewer: bool) -> dict[str, Any]:
        key = REVIEWER.id if reviewer else EXECUTOR.id
        if key not in self.quotes:
            raise CapabilityError("Check the model connection and independent review")
        return self.quotes[key]


def approved(quote: dict[str, Any], pin: dict[str, Any]) -> dict[str, Any]:
    return {
        **quote,
        "model_source": pin["source"],
        "credential_revision": pin["revision"],
        "role_version": pin["role_version"],
    }


async def resolve_models(
    svc: InstructionRequests,
    owner: str,
    session: dict[str, Any],
    currency: str,
    *,
    requirement: ReviewRequirement | None = None,
    selections: dict[str, dict[str, Any]] | None = None,
    frozen: dict[str, dict[str, Any]] | None = None,
) -> InstructionModels:
    result = InstructionModels()
    choices = selections or {}
    prefs = await svc.repo.get_prefs(owner) if frozen is None else {}
    executor = result.select(
        EXECUTOR,
        svc.credentials,
        svc.account_options(owner, session, currency),
        svc.is_default,
        prefs.get("role_bindings", {}).get(EXECUTOR.id),
        choices,
        frozen,
    )
    if not executor:
        if requirement:
            result.rows.append(
                dict(
                    role=REVIEWER.id,
                    role_version=REVIEWER.version,
                    options=[],
                    inherited=None,
                    inherited_source="personal" if prefs.get("reviewer") else "default",
                    source=None,
                    selected=None,
                    issue="executor_required",
                )
            )
        return result
    base = await svc.account_quote(owner, session, currency, pin=executor)
    policy = svc.formal.review_policy
    family = None
    review = []
    gap = None
    if policy and requirement:
        catalog = await policy.choices(
            svc.repo,
            owner,
            requirement,
            sandbox=session["sandbox_id"],
            producer_route=RouteKey(provider=base["provider"], model=base["model"]),
            prices=svc.prices,
        )
        family = catalog["producer"]["family"] if catalog["producer"] else None
        gap = catalog["gap"]
        for item in catalog["options"]:
            q = item["quote"]
            key = item["pin"]["credential_id"]
            if q and q["currency"] == currency and key in svc.credentials:
                review.append(
                    {
                        **q,
                        "credential_id": key,
                        **({"family": item["family"]} if item["family"] else {}),
                    }
                )
    elif requirement == "different_model_family":
        gap = "family_unverified"
    elif requirement:
        review = [base]
    if family:
        base = {**base, "family": family}
    result.quotes[EXECUTOR.id] = base
    if not requirement:
        return result
    reviewer = result.select(
        REVIEWER,
        svc.credentials,
        review,
        lambda q: (
            matches(q, base)
            or (requirement == "different_model_family" and len(review) == 1)
        ),
        prefs.get("reviewer"),
        choices,
        frozen,
        gap=gap,
    )
    if reviewer:
        route = next(q for q in review if matches(q, reviewer))
        account = await svc.repo.model_request_credential(owner, route["credential_id"])
        if not account or account["revision"] != reviewer["revision"]:
            raise CapabilityError("Review account changed")
        if not matches(route, base) or route["base_url"] != base["base_url"]:
            route = {**route, "review_connection": True}
        if requirement == "different_model_family":
            if not family or not route.get("family") or family == route["family"]:
                raise CapabilityError("Independent model families must be verified")
            route = {**route, "producer_family": family}
        result.quotes[REVIEWER.id] = approved(route, reviewer)
    return result


def uses_instructions(graph: ExpandedPlan | None) -> bool:
    from app.domain.workbench.formal_method_generated import ToolProcedure

    return bool(
        graph
        and any(
            isinstance(proc := n.definition.procedure, ToolProcedure)
            and proc.implementation.kind
            in ("skill_instruction", "registered_instruction")
            for n in graph.leaf_nodes
        )
    )


async def models_for_graph(
    service: FindExpertService,
    owner: str,
    task: dict[str, Any],
    definition: FormalMethodDefinition,
    graph: ExpandedPlan | None,
    selections: dict[str, dict[str, Any]] | None,
) -> InstructionModels:
    from app.domain.workbench.formal_method_plan_generated import review_group

    if not service.instruction_service or not uses_instructions(graph):
        return InstructionModels()
    edge = review_group(definition.procedure)
    if service.formal_registry is None:
        raise CapabilityError("Cannot confirm the model authority of this method")
    methods = service.formal_registry.methods
    svc = await service.instruction_service(methods, owner)
    session = await methods.repo.get_session(
        str(task["session_id"]), owner_actor_id=owner
    )
    return await resolve_models(
        svc,
        owner,
        session,
        "CNY",
        selections=selections,
        requirement=edge.requirement if edge else None,
    )
