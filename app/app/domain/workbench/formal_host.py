"""Additional operation-bound checks for a pinned formal host action."""

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_adapter import host_kind
from app.domain.workbench.formal_execution import (
    FormalTaskSnapshot,
    dependency_for_step,
    direct_procedure,
    execution_slot,
    execution_steps,
    expanded_plan,
    recursive_plan,
    validate_values,
)
from app.domain.workbench.formal_method_admission_generated import FormalMethodSource
from app.domain.workbench.formal_method_execution_generated import bounded_json


def check_host_inputs(snapshot: FormalTaskSnapshot) -> None:
    try:
        if snapshot.caller != "host":
            raise ValueError("A model probe cannot use the direct host entry")
        procedure = direct_procedure(snapshot.draft)
        if len(snapshot.draft.definition.access_requirements) != 1:
            raise ValueError(
                "Host execution requires one complete operation permission"
            )
        bounded_json(snapshot.arguments)
        validate_values(procedure.inputs, snapshot.arguments)
    except (ValueError, TypeError, RecursionError) as exc:
        raise CapabilityError(
            "Arguments or permissions do not match the supported formal operation"
        ) from exc


def host_call_key(task_id: str, slot: str = "direct") -> str:
    # A replacement Attempt must never create another external action for the
    # same persisted case repetition. A fresh execution requires a fresh Task.
    return "formal-host:" + task_id + ":" + slot


def host_intent_digest(intent: dict) -> str:
    original = {
        k: v
        for k, v in intent.items()
        if k
        not in ("approval_token", "authorization", "result", "business_approval_ref")
    }
    if original.get("execution_kind") == "formal_script":
        # The collector adds this flag after usage settlement, then removes it
        # when the isolated job is released. It is never an approval input.
        original.pop("script_cleanup_pending", None)
    host = dict(original["formal_host"])
    host.pop("attempt_id")
    return digest({**original, "formal_host": host})


def validate_host_call(task: dict, attempt: dict, call: dict) -> FormalMethodSource:
    from app.domain.workbench.formal_execution import host_snapshot

    snapshot = host_snapshot(task)
    from app.domain.workbench.formal_execution import FormalTaskSnapshot

    if isinstance(snapshot, FormalTaskSnapshot) and snapshot.program_excerpt:
        from app.domain.workbench.formal_model import validate_model_call

        validate_model_call(task, attempt, call)
        if not snapshot.draft.source:
            raise CapabilityError("Missing pinned program")
        return snapshot.draft.source
    host = call["detail"].get("formal_host") or {}
    source = snapshot.draft.source
    refs = attempt.get("refs") or {}
    slot, method_id, arguments_digest = (
        "direct",
        str(snapshot.method_id),
        digest(snapshot.arguments),
    )
    if snapshot.dependencies:
        steps = execution_steps(snapshot)
        index = refs.get("step_index")
        if not isinstance(index, int) or not 0 <= index < len(steps):
            raise CapabilityError("Formal step index is invalid")
        step = steps[index]
        frozen = dependency_for_step(snapshot, step)
        from app.domain.workbench.ordinary_expert import ConsumerPlan

        slot = execution_slot(snapshot, index)
        source = (
            snapshot.execution_source(frozen, slot)
            if isinstance(snapshot, ConsumerPlan)
            else snapshot.execution_source(frozen)
        )
        method_id = str(frozen.reference.method_id)
        arguments_digest = refs.get("arguments_digest")
        if (
            refs.get("kind") != "formal_orchestration_step"
            or refs.get("slot") != slot
            or refs.get("reference") != frozen.reference.model_dump(mode="json")
            or host.get("reference") != refs["reference"]
            or host.get("parent_method_id")
            != (
                str(
                    next(
                        n.reference.method_id
                        for n in expanded_plan(snapshot).nodes
                        if n.path
                        == expanded_plan(snapshot).leaf_nodes[index].parent_path
                    )
                )
                if recursive_plan(snapshot)
                and expanded_plan(snapshot).leaf_nodes[index].parent_path
                else str(snapshot.method_id)
            )
            or host.get("method_call_id") != refs.get("method_call_id")
            or str(call.get("parent_call_id")) != refs.get("method_call_id")
            or host.get("inputs_digest") != arguments_digest
            or not arguments_digest
        ):
            raise CapabilityError("Formal dependency invocation changed")
        if recursive_plan(snapshot):
            from app.domain.workbench.formal_recursive import TREE_ADAPTER

            node = expanded_plan(snapshot).leaf_nodes[index]
            if (
                refs.get("path") != list(node.path)
                or host.get("path") != list(node.path)
                or host.get("adapter") != TREE_ADAPTER
                or host.get("parent_method_call_id")
                != refs.get("parent_method_call_id")
                or host.get("root_method_call_id") != refs.get("root_method_call_id")
            ):
                raise CapabilityError("Formal recursive call path changed")

    from app.domain.workbench.ordinary_expert import ConsumerPlan

    origin = (
        snapshot.identity()
        if isinstance(snapshot, ConsumerPlan)
        else {
            "run_id": str(snapshot.run_id),
            "case_id": snapshot.case_id,
            "repetition": snapshot.repetition,
        }
    )
    if (
        snapshot.caller != "host"
        or call.get("kind") != "tool"
        or call.get("origin") != "managed"
        or source is None
        or call["detail"].get("execution_kind")
        != host_kind(source, instruction_leaf=bool(snapshot.dependencies))
        or str(call.get("owner_actor_id")) != str(task["owner_actor_id"])
        or str(call.get("session_id")) != str(task["session_id"])
        or str(call.get("task_id")) != str(task["id"])
        or str(call.get("attempt_id")) != str(attempt["id"])
        or host.get("task_id") != str(task["id"])
        or host.get("attempt_id") != str(attempt["id"])
        or host.get("snapshot_digest") != task["pack_digest"]
        or host.get("slot") != slot
        or any(host.get(k) != v for k, v in origin.items())
        or host.get("method_id") != method_id
        or source is None
        or host.get("source_digest") != source.fingerprint()
        or digest(call["detail"].get("arguments")) != arguments_digest
        or call.get("call_key") != host_call_key(str(task["id"]), slot)
        or not call.get("parent_call_id")
    ):
        raise CapabilityError("Formal call evidence belongs to different work")
    if ref := call["detail"].get("business_approval_ref"):
        from app.domain.workbench.ordinary_expert import decision_ref

        if not isinstance(snapshot, ConsumerPlan) or call.get("interaction_id"):
            raise CapabilityError("Wrong authority for this formal call")
        approval = snapshot.business_actions.get(slot)
        if not approval or not approval.approved or decision_ref(task, approval) != ref:
            raise CapabilityError("The confirmed action changed")
    if call["digest"] != host_intent_digest(call["detail"]):
        raise CapabilityError("Formal operation evidence changed after approval")
    return source
