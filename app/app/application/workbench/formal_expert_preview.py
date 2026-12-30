"""Read-only consumer preview of the fixed invocation graph and its input provenance."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.application.workbench.method_access import check_requirement
from app.application.workbench.preparation_accounts import exact_policy, slot_of
from app.domain.workbench.capabilities import CapabilityError, require_open_protocol
from app.domain.workbench.commission_budget import CommissionBudget
from app.domain.workbench.formal_method_admission_generated import FormalMethodSource
from app.domain.workbench.formal_method_compiler_generated import FrozenMethod
from app.domain.workbench.formal_method_generated import (
    CallerValue,
    FormalMethodDefinition,
    LiteralValue,
    MethodRef,
    Orchestration,
    ReviewPhaseStep,
    StepValue,
    ToolProcedure,
    ValueSlot,
)
from app.domain.workbench.formal_method_plan_generated import (
    BatchItem,
    BatchRows,
    ExpandedPlan,
    InvalidObjectList,
    PlanNode,
    SlotSourcePolicyError,
    UnmatchedCandidate,
    expand_unique_plan,
    review_group,
    select_plan,
    unique_plan,
    verify_plan_source_policies,
)
from app.domain.workbench.method_authorization import (
    METHOD_SCOPE_HOURS,
)
from app.domain.workbench.tool_operations import OperationCatalog

if TYPE_CHECKING:
    from app.application.workbench.find_expert import FindExpertService
    from app.application.workbench.registry_catalog import SceneRegistry


async def fixed_graph(
    registry: SceneRegistry,
    owner: str,
    selected: MethodRef | dict[str, Any],
    definition: FormalMethodDefinition,
    values: dict[str, Any],
    *,
    temporary: bool = False,
) -> tuple[ExpandedPlan | None, str | None]:
    """Resolve only a deterministic graph, one qualified frontier at a time."""
    try:
        definition = select_plan(definition, values)
    except InvalidObjectList:
        return None, "invalid_object_list"
    except UnmatchedCandidate:
        return None, "candidate_unmatched"
    root = MethodRef.model_validate(selected)
    frontier = [definition]
    resolved = {}
    try:
        for depth in range(16):
            needed = set()
            for current in frontier:
                if isinstance(current.procedure, Orchestration):
                    if current.procedure.collaboration and not review_group(
                        current.procedure
                    ):
                        return None, "collaboration"
                    for step in unique_plan(current, allow_conditions=depth == 0):
                        needed.add(step.candidates[0])
            needed -= resolved.keys()
            if not needed:
                break
            if root in needed or len(needed) + len(resolved) > 1000:
                return None, "unsupported_graph"
            found = await registry.closure_definitions(
                owner, root, needed, temporary=temporary
            )
            if found.keys() != needed:
                return None, "dependency_unavailable"
            resolved.update(found)
            frontier = found.values()
        else:
            return None, "unsupported_graph"
        graph = expand_unique_plan(
            root.method_id,
            definition,
            {
                (ref.method_id, ref.version): FrozenMethod(ref, d)
                for ref, d in resolved.items()
            },
        )
    except ValueError:
        return None, "unsupported_graph"
    return graph, None


def project_arguments(node, parent_values, parent_pending):
    values, pending = {}, {}
    for key, item in node.step.inputs.items():
        binding = item.binding
        if isinstance(binding, BatchItem):
            values[key] = binding.object_id
        elif isinstance(binding, BatchRows):
            pending[key] = {
                "step": [*node.parent_path, binding.step],
                "output": binding.output,
                "objects": [
                    {"step": k, "object_id": obj} for k, obj in binding.members
                ],
            }
        elif isinstance(binding, LiteralValue):
            values[key] = binding.value
        elif isinstance(binding, CallerValue):
            if binding.name in parent_values:
                values[key] = parent_values[binding.name]
            elif binding.name in parent_pending:
                pending[key] = parent_pending[binding.name]
        elif isinstance(binding, StepValue):
            pending[key] = {
                "step": [*node.parent_path, binding.step],
                "output": binding.output,
            }
    return values, pending


def mcp_quote(
    leaf: PlanNode,
    proc: ToolProcedure,
    root: dict[str, Any],
    accounts: dict[str, dict[str, Any]],
    assets: dict[str, dict[str, Any]],
    operations: OperationCatalog,
    values: dict[str, Any],
    pending: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    impl = proc.implementation
    requirements = leaf.definition.access_requirements
    if len(requirements) != 1:
        return None, "permission_unresolved"
    need = requirements[0]
    key = slot_of(root, leaf, need)
    pin = accounts.get(key)
    if not pin:
        return None, "account_unresolved"
    asset = assets.get(pin["asset_id"])
    if not asset or asset["status"] != "active" or asset["revision"] != pin["revision"]:
        return None, "account_unresolved"
    try:
        registration, policy = exact_policy(asset, operations, impl, need)
        from app.domain.workbench.match_requirements import digest

        if digest([key, policy.policy_digest]) != pin["policies_digest"]:
            return None, "operation_changed"
        if not (values.keys() | pending.keys()) <= set(
            need.data_transfer.argument_fields
        ):
            return None, "operation_unverified"
        if not pending and all(
            name in values or (not slot.required and slot.on_missing == "omit")
            for name, slot in proc.inputs.items()
        ):
            registration.validate_arguments(values)
            check_requirement(need, policy, values)
    except CapabilityError:
        return None, "operation_unverified"
    cost = policy.formal_execution_cost
    if cost is None:
        return None, "operation_unverified"
    return {
        "maximum": cost.incremental_cost,
        "currency": cost.currency,
        "basis": policy.policy_digest,
        "_policy": policy,
        "asset_id": asset["id"],
        "revision": asset["revision"],
    }, None


async def execution_preview(
    task: dict[str, Any],
    revision: int,
    selected: dict[str, Any],
    review_digest: str,
    definition: FormalMethodDefinition,
    slots: dict[str, ValueSlot],
    bindings: dict[str, Any],
    graph: ExpandedPlan | None,
    graph_issue: str | None,
    invalid_materials: list[str],
    invalid_accounts: list[str],
    assets: list[dict[str, Any]],
    service: FindExpertService,
    owner: str,
    subject: str | None,
    *,
    scope: CommissionBudget,
    temporary: bool = False,
) -> tuple[
    dict[str, Any], dict[tuple[str, ...], FormalMethodSource], dict[str, dict[str, Any]]
]:
    from app.application.workbench.ordinary_material import (
        material_inputs,
        read_source_and_quote,
    )

    values, pins, issues = material_inputs(graph, bindings)
    bindings = {**bindings, "values": values}
    if service.formal_registry is None:
        raise CapabilityError("The expert directory is unavailable")
    methods = service.formal_registry.methods
    operations = methods.operations
    local_sources = {}
    root_ref = MethodRef.model_validate(selected)

    def issue(code, path=(), slot=None):
        issues.append({"code": code, "path": list(path), "slot": slot})

    if graph is not None:
        try:
            verify_plan_source_policies(
                definition, graph, reject_root_constrained_inputs=True
            )
        except SlotSourcePolicyError as exc:
            issue("slot_source_policy_required", slot=exc.slot)

    for name, slot in slots.items():
        if name not in bindings["values"] and (
            slot.required or slot.on_missing != "omit"
        ):
            issue("input_required", slot=name)
    for name in invalid_materials:
        issue("material_unavailable", slot=name)
    for name in invalid_accounts:
        issue("account_unavailable", slot=name)
    if graph_issue:
        issue(graph_issue)
    total = Decimal(0)
    priced = graph is not None
    steps, experts = [], []
    assets_by_id = {a["id"]: a for a in assets}
    contexts: dict[tuple[str, ...], tuple[dict[str, Any], dict[str, Any]]] = {
        (): (bindings["values"], {})
    }
    review_edge = (
        review_group(definition.procedure)
        if isinstance(definition.procedure, Orchestration)
        else None
    )
    from app.application.workbench.instruction_models import models_for_graph

    models = await models_for_graph(
        service, owner, task, definition, graph, bindings["model_choices"]
    )
    if not bindings["model_choices"].keys() <= models.pins.keys():
        issue("model_selection_changed")
    if review_edge:
        from app.application.workbench.collaboration_runtime import check_review_rules
        from app.domain.workbench.collaboration_rules import CollaborationConflict

        try:
            await check_review_rules(service.repo, task)
        except CollaborationConflict:
            issue("collaboration_conflict")
    for node in graph.nodes if graph else ():
        values, pending = project_arguments(node, *contexts[node.parent_path])
        if node.kind != "tool":
            experts.append(
                {
                    "path": list(node.path),
                    "reference": node.reference.model_dump(mode="json"),
                    "title": node.definition.capability_declaration.title,
                    "outputs": list(node.step.outputs),
                }
            )
            contexts[node.path] = values, pending
            continue
        proc = node.definition.procedure
        if not isinstance(proc, ToolProcedure):
            raise CapabilityError("Expected a registered tool method")
        role = (
            node.step.role if isinstance(node.step, ReviewPhaseStep) else node.step.id
        )
        reviewing = bool(review_edge and role == review_edge.reviewer)
        kind = proc.implementation.kind
        quote = None
        require_open_protocol(kind)
        if kind == "mcp":
            accounts = {
                k: p
                for k, p in bindings["accounts"].items()
                if k not in invalid_accounts
            }
            quote, problem = mcp_quote(
                node,
                proc,
                selected,
                accounts,
                assets_by_id,
                operations,
                values,
                pending,
            )
            if problem:
                issue(problem, node.path)
        elif node.path in pins:
            try:
                local_sources[node.path], quote = await read_source_and_quote(
                    methods,
                    owner,
                    subject,
                    node,
                    values,
                    root_ref=root_ref,
                    temporary=temporary,
                )
            except CapabilityError:
                issue("operation_unverified", node.path)
        elif kind in (
            "skill_script",
            "registered_script",
            "skill_instruction",
            "registered_instruction",
        ):
            from app.application.workbench.ordinary_local_tools import local_tool_quote
            from app.domain.workbench.errors import WorkbenchError

            if (kind.endswith("_script") and not service.script_enabled) or (
                kind.endswith("_instruction") and not service.instruction_service
            ):
                issue("driver_unavailable", node.path)
            elif (
                kind.endswith("_instruction")
                and ("reviewer" if reviewing else "executor") not in models.pins
            ):
                issue("model_unresolved", node.path)
            else:
                try:
                    local_sources[node.path], quote = await local_tool_quote(
                        service,
                        owner,
                        subject,
                        task,
                        node,
                        values,
                        pending,
                        reviewer=reviewing,
                        models=models,
                        root_ref=root_ref,
                        temporary=temporary,
                    )
                except (WorkbenchError, ValueError):
                    issue("local_tool_unavailable", node.path)
        else:
            issue("quote_unavailable", node.path)
        policy = quote.pop("_policy", None) if quote else None
        if quote:
            total += Decimal(quote["maximum"])
        else:
            priced = False
        steps.append(
            {
                "path": list(node.path),
                "reference": node.reference.model_dump(mode="json"),
                "kind": kind,
                "human_role": proc.human_role,
                "ai_role": "reviewer"
                if reviewing and proc.ai_role == "executor"
                else proc.ai_role,
                "title": node.definition.capability_declaration.title,
                "account": (
                    assets_by_id[quote["asset_id"]]["detail"].get("account_label")
                    or assets_by_id[quote["asset_id"]]["name"]
                )
                if quote and "asset_id" in quote
                else None,
                "permissions": [
                    {
                        "operations": list(r.operations),
                        "destination": r.data_transfer.destination,
                        "fields": list(r.data_transfer.argument_fields),
                        "purpose": r.data_transfer.purpose,
                    }
                    for r in node.definition.access_requirements
                ],
                **({"material": pins[node.path]} if node.path in pins else {}),
                **(
                    {"independent_review_of": " / ".join(review_edge.producers)}
                    if review_edge and reviewing
                    else {}
                ),
                **(
                    {"review_phase": node.step.phase}
                    if isinstance(node.step, ReviewPhaseStep)
                    else {}
                ),
                "from_outputs": pending,
                "_approval_inputs": (values, policy),
                "quote": quote,
            }
        )
    limit = bindings["budget"]["limit"]
    choices = []
    if graph and isinstance(definition.procedure, Orchestration):
        for template in definition.procedure.steps:
            rule = template.candidate_choice
            if rule:
                source = template.inputs[rule.input].binding
                if isinstance(source, CallerValue):
                    value = bindings["values"][source.name]
                    selected_node = next(
                        n for n in graph.nodes if n.path == (template.id,)
                    )
                    choices.append(
                        {
                            "step": template.id,
                            "input": source.name,
                            "value": value,
                            "reference": selected_node.reference.model_dump(
                                mode="json"
                            ),
                        }
                    )
    review_budget = None
    if review_edge and graph and isinstance(definition.procedure, Orchestration):
        proc = definition.procedure
        comparison = (proc.collaboration or {})[review_edge.reviewer].comparison
        if comparison:
            reworks = min(
                comparison.max_reworks,
                proc.max_steps // 3 - 1,
                (proc.max_expansions - 1) // 3 - 1,
            )
            review_budget = {
                "max_reworks": reworks,
                "maximum_with_reworks": format(total * (1 + reworks), "f")
                if priced
                else None,
            }
    needed = (
        review_budget["maximum_with_reworks"]
        if review_budget
        else format(total, "f")
        if priced
        else None
    )
    work_budget = scope.offer(limit, needed)
    available = work_budget["available"]
    if work_budget["blocked"] or (limit is not None and available is None):
        issue("budget_unverified")
    elif work_budget["exceeds"] or (
        not priced and isinstance(available, str) and total > Decimal(available)
    ):
        issue("budget_exceeded")
    return (
        {
            "work_budget": work_budget,
            **({"review_budget": review_budget} if review_budget else {}),
            **({"choices": choices} if choices else {}),
            **(
                {
                    "object_batch": {
                        "maximum": definition.procedure.object_batch.max_objects,
                        "on_missing": definition.procedure.object_batch.on_missing,
                        "members": [
                            {"step": n.step.id, "object_id": port.binding.object_id}
                            for n in graph.nodes
                            if not n.parent_path
                            for port in n.step.inputs.values()
                            if isinstance(port.binding, BatchItem)
                        ],
                    }
                }
                if graph
                and isinstance(definition.procedure, Orchestration)
                and definition.procedure.object_batch
                else {}
            ),
            **(
                {"subexperts": experts, "scope_hours": METHOD_SCOPE_HOURS}
                if experts
                else {}
            ),
            "task_id": str(task["id"]),
            "revision": revision,
            "reference": selected,
            "review_digest": review_digest,
            "bindings": bindings,
            "model_rows": models.rows,
            "task_models": models.pins,
            "steps": steps,
            "issues": issues,
            "estimated_maximum": format(total, "f") if priced else None,
            "currency": "CNY",
        },
        local_sources,
        models.quotes,
    )
