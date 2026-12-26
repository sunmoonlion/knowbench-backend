"""Read-only trial model review. Bind the author's exact execution, never a method version."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.instruction_models import resolve_models, retain_rates
from app.application.workbench.turn_models import (
    RouteWithheld,
    require_turn_route,
    turn_models,
)
from app.domain.workbench.ai_roles import EXECUTOR, REVIEWER
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_admission_generated import FrozenFormalMethod
from app.domain.workbench.formal_method_compiler_generated import FrozenMethod
from app.domain.workbench.formal_method_execution_generated import (
    FormalMethodExecutionRequest,
    TrialModelPreview,
    TrialModels,
    fingerprint,
)
from app.domain.workbench.formal_method_generated import (
    Orchestration,
    ReviewPhaseStep,
    ToolProcedure,
)
from app.domain.workbench.formal_method_plan_generated import (
    expand_unique_plan,
    review_group,
    select_plan,
)

if TYPE_CHECKING:
    from app.application.workbench.default_agent import Assignment
    from app.application.workbench.formal_test_runs import FormalExecutions
    from app.application.workbench.instruction_requests import InstructionRequests


def activity(
    request: FormalMethodExecutionRequest, dependencies: Sequence[FrozenFormalMethod]
) -> list[tuple[int, int, int]]:
    """Outer model cases and model-backed methods are separate execution paths."""
    cases = request.execution.suite.cases
    procedure = request.draft.definition.procedure
    if isinstance(procedure, ToolProcedure):
        instruction = procedure.implementation.kind in (
            "skill_instruction",
            "registered_instruction",
        )
        return [(int(instruction or c.uses_probe), 0, c.repetitions) for c in cases]
    definitions = {
        (f.reference.method_id, f.reference.version): FrozenMethod(
            f.reference, f.draft.definition
        )
        for f in dependencies
    }
    edge = review_group(procedure)
    counts = []
    for case in cases:
        selected = select_plan(request.draft.definition, case.input.values)
        graph = expand_unique_plan(request.method_id, selected, definitions)
        execute = review = 0
        for node in graph.leaf_nodes:
            impl = node.definition.procedure
            if not isinstance(impl, ToolProcedure) or impl.implementation.kind not in (
                "skill_instruction",
                "registered_instruction",
            ):
                continue
            name = (
                node.step.role
                if isinstance(node.step, ReviewPhaseStep)
                else node.path[0]
            )
            if edge and name == edge.reviewer:
                review += 1
            else:
                execute += 1
        counts.append((execute, review, case.repetitions))
    return counts


def probe_option(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    return {k: v for k, v in item.items() if k != "connection_id"} | dict(
        maximum=None, currency="CNY", price_as_of=None, family=None
    )


def _probe_policy(sandbox: dict[str, Any], option: dict[str, Any] | None) -> str:
    return fingerprint(
        [
            str(sandbox["id"]),
            str(sandbox.get("provision_revision")),
            sandbox.get("app_server_url"),
            sandbox.get("codex_version"),
            option,
        ]
    )


def probe_approval(task: dict[str, Any], session: dict[str, Any]) -> TrialModels:
    """Use the same approved model for the dedicated thread and its only turn."""
    from app.domain.workbench.formal_execution import snapshot_for_task

    snapshot = snapshot_for_task(task)
    models = snapshot.models
    if (
        not snapshot.uses_probe
        or not models
        or set(models.roles) != {EXECUTOR.id}
        or str(models.sandbox_id) != str(session["sandbox_id"])
        or models.roles["executor"].role_version != EXECUTOR.version
    ):
        raise RouteWithheld()
    return models


async def require_probe_route(
    repo: WorkbenchStore,
    task: dict[str, Any],
    session: dict[str, Any],
    assignment: Assignment,
    linked: dict[str, Any] | None,
) -> None:
    """Verify the original approval against the channel that would receive the input."""
    models = probe_approval(task, session)
    role = models.roles["executor"]
    sandbox, current = await require_turn_route(
        repo, session, assignment, linked=linked
    )
    if (
        assignment.ai_role != EXECUTOR.id
        or assignment.model_basis != models.basis.removeprefix("sha256:")
        or assignment.role_version != role.role_version
        or assignment.model_source != role.source
        or sandbox["status"] == "deleted"
        or role.policy != _probe_policy(sandbox, current)
    ):
        raise RouteWithheld()


async def probe_models(
    repo: WorkbenchStore,
    owner: str,
    sandbox: dict[str, Any],
    choices: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    available = await turn_models(
        repo, owner, sandbox, kind="formal_probe", role=EXECUTOR
    )
    selected = choices.get(EXECUTOR.id)
    current = available.inherited
    if selected:
        current = next(
            (
                item
                for item in available.options
                if all(item[k] == v for k, v in selected.items())
            ),
            None,
        )
    source = "personal" if available.personal else "default"
    row: dict = dict(
        role=EXECUTOR.id,
        role_version=EXECUTOR.version,
        options=[probe_option(i) for i in available.options],
        selected=probe_option(current),
        inherited=probe_option(available.inherited),
        inherited_source=source,
        source="task" if selected else source,
        issue=None if current else "unavailable",
    )
    return [row], {EXECUTOR.id: _probe_policy(sandbox, current)}


def unapproved(request: FormalMethodExecutionRequest) -> FormalMethodExecutionRequest:
    return request.model_copy(
        update={"execution": request.execution.model_copy(update={"models": None})}
    )


async def review_models(
    service: FormalExecutions,
    owner: str,
    request: FormalMethodExecutionRequest,
    choices: dict[str, dict[str, Any]],
    dependencies: Sequence[FrozenFormalMethod],
) -> tuple[TrialModelPreview, dict[str, dict[str, Any]]]:
    base = unapproved(request)
    request_digest = base.fingerprint()
    try:
        counts = activity(base, dependencies)
    except ValueError as exc:
        raise CapabilityError("Trial cases do not resolve to a supported plan") from exc
    issues = []
    rows: list[dict] = []
    policies = {}
    quotes = {}
    approved = None
    maximum = None
    required = set()
    if any(c[0] for c in counts):
        required.add(EXECUTOR.id)
    if any(c[1] for c in counts):
        required.add(REVIEWER.id)
    if not choices.keys() <= required:
        issues.append("role_not_used")
    if required:
        sandbox = await service.repo.current_sandbox(owner, for_update=True)
        if not sandbox:
            raise CapabilityError("A model trial needs the author's sandbox")
        if request.execution.model_probe:
            rows, policies = await probe_models(service.repo, owner, sandbox, choices)
        else:
            procedure = request.draft.definition.procedure
            factory = (
                service.capabilities.instruction_service
                if isinstance(procedure, Orchestration)
                else service.instruction_service
            )
            if not factory:
                raise CapabilityError("Isolated instruction execution is disabled")
            engine = await factory(service.formal, owner)
            edge = review_group(procedure)
            models = await resolve_models(
                engine,
                owner,
                {"sandbox_id": sandbox["id"]},
                request.execution.budget.currency,
                requirement=edge.requirement
                if edge and REVIEWER.id in required
                else None,
                selections=choices,
            )
            rows = models.rows
            quotes = models.quotes
            policies = {key: fingerprint(q) for key, q in quotes.items()}
        if required != {row["role"] for row in rows} or any(
            row["issue"] for row in rows
        ):
            issues.append("model_unavailable")
        if not issues:
            roles = {
                row["role"]: {
                    **row["selected"],
                    "role_version": row["role_version"],
                    "source": row["source"],
                    "policy": policies[row["role"]],
                }
                for row in rows
            }
            if not request.execution.model_probe:
                prices = {
                    key: Decimal(value["maximum"]) for key, value in roles.items()
                }
                per_case = (
                    Decimal(request.execution.budget.limit) / sum(c[2] for c in counts)
                ).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
                costs = [
                    (
                        prices[EXECUTOR.id] * execute
                        + prices.get(REVIEWER.id, Decimal(0)) * review,
                        repetitions,
                    )
                    for execute, review, repetitions in counts
                ]
                maximum = str(sum(cost * n for cost, n in costs))
                if any(cost > per_case for cost, n in costs):
                    issues.append("budget_exceeded")
            if not issues:
                sid = str(sandbox["id"])
                approved = dict(
                    basis=fingerprint([request_digest, sid, roles, counts]),
                    sandbox_id=sid,
                    roles=roles,
                )
    return TrialModelPreview.model_validate(
        dict(
            request_digest=request_digest,
            approval=approved,
            rows=rows,
            issues=issues,
            maximum=maximum,
        )
    ), quotes


async def check_models(
    service: FormalExecutions,
    owner: str,
    request: FormalMethodExecutionRequest,
    dependencies: Sequence[FrozenFormalMethod],
) -> None:
    supplied = request.execution.models
    review, quotes = await review_models(
        service, owner, request, supplied.choices() if supplied else {}, dependencies
    )
    if "budget_exceeded" in review.issues:
        raise CapabilityError("Trial model cost exceeds the approved case budget")
    if review.issues or supplied != review.approval:
        raise CapabilityError(
            "Review the original case, model account and price before starting"
        )
    await retain_rates(service.repo, owner, quotes.values())


async def approved_trial(
    svc: InstructionRequests, approval: TrialModels | None, session: dict[str, Any]
) -> tuple[InstructionRequests, dict[str, dict[str, Any]]]:
    if approval is None or str(approval.sandbox_id) != str(session["sandbox_id"]):
        raise CapabilityError(
            "Trial model approval is missing or belongs to another sandbox"
        )
    return await svc.at_policies([r.policy for r in approval.roles.values()]), {
        key: role.model_dump(
            mode="json",
            include={
                "provider",
                "model",
                "credential_id",
                "revision",
                "connection_name",
                "role_version",
                "source",
            },
        )
        for key, role in approval.roles.items()
    }


def check_route(approval: TrialModels | None, role: str, quote: dict[str, Any]) -> None:
    if role not in ("executor", "reviewer"):
        raise CapabilityError("Unrecognized trial role")
    item = approval.roles.get(role) if approval else None
    if not item or item.policy != fingerprint(quote):
        raise CapabilityError("The approved trial route or tariff changed")


async def probe_assignment(
    repo: WorkbenchStore, task: dict[str, Any], assignment: Assignment
) -> Assignment:
    """Pin only the model from this accepted run. Dispatch rechecks the mount."""
    from app.domain.workbench.ai_roles import DEFAULT_MODEL, RoleUnavailable
    from app.domain.workbench.review_routes import ModelConnection

    owner = str(task["owner_actor_id"])
    session = await repo.get_session(str(task["session_id"]), owner_actor_id=owner)
    models = probe_approval(task, session)
    role = models.roles["executor"]
    if (
        assignment.ai_role != EXECUTOR.id
        or role.role_version != assignment.role_version
    ):
        raise RoleUnavailable()
    sandbox = await repo.get_sandbox(str(models.sandbox_id), owner_actor_id=owner)
    connection = None
    if role.credential_id:
        connection = ModelConnection(
            credential_id=role.credential_id, provider=role.provider, model=role.model
        )
    elif role.source != "default" or (role.provider, role.model) != (
        DEFAULT_MODEL.provider,
        DEFAULT_MODEL.model,
    ):
        raise RoleUnavailable()
    return assignment.bind_turn(
        connection,
        source=role.source,
        revision=role.revision,
        basis=models.basis.removeprefix("sha256:"),
        sandbox_revision=str(sandbox["provision_revision"]),
    )
