"""Ordinary fixed expert delegations share the host driver and its per-action approvals."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.ledger import Ledger
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.formal_execution import plan_slot, same_implementation
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodDraft,
    FormalMethodSource,
)
from app.domain.workbench.formal_method_generated import (
    FormalMethodDefinition,
    MethodRef,
)
from app.domain.workbench.formal_method_plan_generated import ExpandedPlan
from app.domain.workbench.incubation_tools import TaskGrants
from app.domain.workbench.models import HandoverRequest
from app.domain.workbench.ordinary_expert import (
    CONFIRMED,
    ConsumerMethod,
    ConsumerPlan,
    ExecutionScope,
)

if TYPE_CHECKING:
    from app.application.workbench.formal_expert_preparation import (
        ExecutionConfirmation,
    )
    from app.application.workbench.formal_methods import FormalMethods


def execution_sources(graph, preview, subject, assets, methods, local_sources):
    """Resolve the consumer's licensed installation, never the publisher's credentials."""
    if not graph or preview["issues"]:
        return {}, "preview_incomplete"
    if any(
        n.path not in local_sources
        and n.definition.procedure.implementation.kind not in ("mcp", "a2a")
        for n in graph.leaf_nodes
    ):
        return {}, "driver_unavailable"
    by_asset = {a["id"]: a for a in assets}
    sources = dict(local_sources)
    for leaf, step in zip(graph.leaf_nodes, preview["steps"], strict=True):
        if leaf.path in local_sources:
            continue
        quote = step["quote"]
        impl = leaf.definition.procedure.implementation
        options = methods._sources(
            by_asset[quote["asset_id"]], subject, now=methods.now()
        )
        matches = [
            s
            for s in options
            if s.license_basis != "pending" and same_implementation(impl, s)
        ]
        if len(matches) != 1:
            return {}, "source_unlicensed"
        sources[leaf.path] = matches[0]
    return sources, None


async def confirm_execution(
    repo: WorkbenchStore,
    owner: str,
    task: dict[str, Any],
    selected: dict[str, Any],
    definition: FormalMethodDefinition,
    graph: ExpandedPlan,
    preview: dict[str, Any],
    sources: dict[tuple[str, ...], FormalMethodSource],
    *,
    temporary: bool = False,
    resources: tuple[ExecutionScope, ...],
    approved_actions: tuple[str, ...],
) -> dict[str, Any]:
    methods = {}
    slot_sources = {}
    nested = graph.depth > 2
    for node in graph.nodes:
        source_for_node = sources[node.path] if node.kind == "tool" else None
        method = ConsumerMethod(
            reference=node.reference,
            draft=FormalMethodDraft(
                definition=node.definition,
                source=source_for_node,
                allowed_callers=("host",),
            ),
        )
        if node.reference in methods:
            if node.kind == "tool" and (
                methods[node.reference].draft.source != source_for_node
            ):
                slot_sources[plan_slot(node.path, nested=nested)] = source_for_node
            elif methods[node.reference] != method:
                raise CapabilityError(
                    "A repeated method requires conflicting definitions"
                )
        else:
            methods[node.reference] = method
    from app.application.workbench.business_actions import decisions
    from app.application.workbench.execution_permissions import confirm_scopes

    plan = ConsumerPlan(
        approved_increase=preview["preview_digest"]
        if preview["work_budget"]["increase"]
        else None,
        task_models=preview["task_models"],
        temporary=temporary,
        match_task_id=task["id"],
        preparation_revision=preview["revision"],
        preview_digest=preview["preview_digest"],
        reference=MethodRef.model_validate(selected),
        draft=FormalMethodDraft(
            definition=definition, source=None, allowed_callers=("host",)
        ),
        arguments=preview["bindings"]["values"],
        dependencies=tuple(methods.values()),
        slot_sources=slot_sources,
        resources=confirm_scopes(preview, nested, resources),
        business_actions=decisions(preview, nested, approved_actions),
        scope_hours=preview.get("scope_hours"),
        policies={
            plan_slot(s["path"], nested=graph.depth > 2): s["quote"]["basis"]
            for s in preview["steps"]
        },
        materials={
            plan_slot(s["path"], nested=graph.depth > 2): s["material"]
            for s in preview["steps"]
            if "material" in s
        },
    )
    session_id = str(task["session_id"])
    result = await Ledger(repo).handover(
        HandoverRequest(
            idempotency_key="ordinary-expert:" + str(task["id"]),
            session_id=session_id,
            profile_id="formal-expert",
            original_input={
                "text": task["original_input"]["input"]["text"],
                **plan.identity(),
            },
            budget_limit=preview["bindings"]["budget"]["limit"],
        ),
        owner_actor_id=owner,
        snapshot=plan,
        continuation_of=str(task["id"]),
    )
    receipt = {
        "task_id": str(result["task_id"]),
        "revision": preview["revision"],
        "preview_digest": plan.preview_digest,
        "snapshot_digest": plan.task_columns()["pack_digest"],
        **approval_receipt(plan),
    }
    await repo.append_event(
        session_id=session_id,
        task_id=str(task["id"]),
        kind="task",
        event_type=CONFIRMED,
        payload=receipt,
    )
    source_id = task["original_input"]["input"].get("source_session")
    if source_id and task["original_input"]["input"].get("followup"):
        # Only trusted duty and handoff continuations link here. Direct intake already linked its prompt.
        source = await repo.get_session(source_id, owner_actor_id=owner)
        if source["kind"] == "work" and str(source["project_id"]) == str(
            task["project_id"]
        ):
            await repo.append_event(
                session_id=source_id,
                kind="session",
                event_type="expert/delegation",
                payload={
                    "match_task_id": str(task["id"]),
                    "project_id": str(task["project_id"]),
                    "question": task["original_input"]["input"]["text"],
                },
            )
    if result["created"] and not result.get("queued_behind"):
        session = await repo.get_session(session_id, owner_actor_id=owner)
        await repo.enqueue_command(
            session_id=session_id,
            sandbox_id=str(session["sandbox_id"]),
            kind="task.drive",
            payload={"task_id": receipt["task_id"]},
        )
    return receipt


def approval_receipt(plan: ConsumerPlan) -> dict[str, Any]:
    return {
        **(
            {"approved_increase": plan.approved_increase}
            if plan.approved_increase
            else {}
        ),
        "resources": [
            s.model_dump(mode="json")
            for s in sorted(plan.resources.values(), key=lambda s: s.scope_id)
        ],
        "approved_actions": sorted(
            a.action_id for a in plan.business_actions.values() if a.approved
        ),
    }


def replay(
    receipt: dict[str, Any], submission: ExecutionConfirmation
) -> dict[str, Any]:
    if (
        receipt["revision"] != submission.revision
        or receipt["preview_digest"] != submission.preview_digest
        or receipt.get("approved_increase") != submission.approved_increase
        or receipt["resources"]
        != [s.model_dump(mode="json") for s in submission.resources]
        or receipt.get("approved_actions") != list(submission.approved_actions)
    ):
        raise IdempotencyConflict(
            "This match already has a different confirmed execution"
        )
    return receipt


async def check_execution(
    methods: FormalMethods,
    owner: str,
    task: dict[str, Any],
    plan: ConsumerPlan,
    grants: TaskGrants | None,
) -> None:
    if grants and not isinstance(grants, frozenset):
        raise CapabilityError("Composition permission cannot authorize a commission")
    repo = methods.repo
    match = await repo.get_task(str(plan.match_task_id), owner_actor_id=owner)
    receipt = await repo.latest_task_payload(str(plan.match_task_id), CONFIRMED)
    if (
        not receipt
        or str(match["session_id"]) != str(task["session_id"])
        or receipt
        != {
            "task_id": str(task["id"]),
            "revision": plan.preparation_revision,
            "preview_digest": plan.preview_digest,
            "snapshot_digest": task["pack_digest"],
            **approval_receipt(plan),
        }
    ):
        raise CapabilityError("Missing matching owner confirmation for this execution")
    from app.application.workbench.execution_permissions import check_scope

    await check_scope(repo, owner, task, plan)
    expected = {d.reference: d.draft.definition for d in plan.dependencies}
    from app.application.workbench.temporary_planning import PLAN
    from app.domain.workbench.planning_capabilities import same_runtime

    adopted = await repo.latest_task_payload(str(plan.match_task_id), PLAN)
    if adopted and (
        not methods.planning_runtime
        or not same_runtime(adopted["runtime"], methods.planning_runtime())
    ):
        raise CapabilityError(
            "The runner changed after the temporary plan was approved"
        )
    if plan.temporary:
        if (
            not adopted
            or not adopted["local_root"]
            or adopted["reference"] != plan.reference.model_dump(mode="json")
            or adopted["definition"] != plan.draft.definition.document()
        ):
            raise CapabilityError(
                "The confirmed temporary root does not match the owner’s sketch"
            )
    else:
        expected[plan.reference] = plan.draft.definition
    allowed = set(grants) if isinstance(grants, frozenset) else set()
    pub_info = (
        None
        if plan.temporary
        else await methods.registry.public_root_publisher(owner, plan.reference)
    )
    if pub_info is not None:
        if plan.reference not in allowed:
            raise CapabilityError("Ordinary method use qualification changed")
        live = await methods.registry.closure_definitions(
            owner,
            plan.reference,
            set(expected),
            temporary=False,
            local_only=True,
            locked=True,
        )
        if live != expected:
            raise CapabilityError("A confirmed method registration changed")
        return
    if set(expected) != allowed:
        raise CapabilityError("Ordinary method use qualification changed")
    live = await methods.registry.local_definitions(owner, allowed)
    if live != expected:
        raise CapabilityError("A confirmed method registration changed")
