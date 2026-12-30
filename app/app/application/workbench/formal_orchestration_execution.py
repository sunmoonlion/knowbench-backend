"""Deterministic formal steps on the existing Task/Attempt/Artifact ledger."""

from __future__ import annotations

import uuid
from dataclasses import asdict
from decimal import Decimal
from typing import Any, Literal

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import formal_conditions
from app.application.workbench.ledger import Ledger
from app.application.workbench.method_calls import root_call
from app.domain.workbench.ai_roles import NO_AI, instruction_role
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_execution import (
    FormalTaskSnapshot,
    dependency_for_step,
    execution_slot,
    execution_steps,
    expanded_plan,
    fixed_step_outputs,
    host_snapshot,
    invocation_definition,
    orchestration_plan,
    recursive_plan,
)
from app.domain.workbench.formal_host import validate_host_call
from app.domain.workbench.formal_method_admission_generated import FrozenFormalMethod
from app.domain.workbench.formal_method_execution_generated import bounded_json
from app.domain.workbench.formal_method_generated import MethodStep, ReviewPhaseStep
from app.domain.workbench.formal_method_plan_generated import (
    bind_step_inputs,
    evaluate_v0_checks,
    export_outputs,
    review_group,
    review_stage_id,
    validate_plan_inputs,
    validate_step_outputs,
)
from app.domain.workbench.formal_recursive import node_artifact, node_key
from app.domain.workbench.ordinary_expert import ConsumerMethod, ConsumerPlan
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
    TASK_TERMINAL,
    AttemptState,
    TaskState,
)


def instruction_phase(snapshot, step, slot):
    """Only a frozen plan can designate the reviewer or return work for revision."""
    if isinstance(step, ReviewPhaseStep):
        return step.phase
    edge = review_group(snapshot.draft.definition.procedure)
    return "review" if edge and edge.reviewer == slot else None


def step_call_key(task_id, slot):
    return "formal-method-step:" + task_id + ":" + slot


def step_identity(task, step, index):
    snapshot = host_snapshot(task)
    if recursive_plan(snapshot):
        from app.domain.workbench.formal_recursive import node_identity

        return node_identity(task, expanded_plan(snapshot).leaf_nodes[index])
    return {
        "identity_basis": "formal_dependency",
        "task_id": str(task["id"]),
        "snapshot_digest": task["pack_digest"],
        "slot": step.id,
        "step_index": index,
        "reference": step.candidates[0].model_dump(mode="json"),
    }


async def save_step_output(repo, task_id, attempt_id, name, outputs):
    artifact = await repo.put_artifact(
        task_id=task_id, attempt_id=attempt_id, name=name, kind="step", content=outputs
    )
    return {key: artifact[key] for key in ("id", "name", "version", "digest")}


async def read_step_output(repo, task_id, attempt_id, name, versions, result):
    """Read the accepted version even when a newer artifact shares its name."""
    if len(versions) != 1:
        raise CapabilityError("Formal dependency has no exact step artifact version")
    version = versions[0]
    if (
        not isinstance(version, dict)
        or type(version.get("version")) is not int
        or version["version"] < 1
        or version.get("name") != name
    ):
        raise CapabilityError("Formal dependency has no exact step artifact version")
    artifact = await repo.get_artifact(
        task_id=task_id, name=name, version=version["version"]
    )
    if (
        artifact is None
        or artifact["kind"] != "step"
        or str(artifact["task_id"]) != str(task_id)
        or str(artifact["attempt_id"]) != str(attempt_id)
        or str(artifact["id"]) != version.get("id")
        or any(artifact[k] != version.get(k) for k in ("name", "version", "digest"))
        or digest(artifact["content"]) != result.get("outputs_digest")
        or artifact["content"] != result.get("outputs")
    ):
        raise CapabilityError("Formal accepted artifact changed")
    return artifact["content"]


async def accepted_step(repo, task, snapshot, index, step, matches):
    if len(matches) != 1:
        raise CapabilityError("Formal dependency does not have one accepted Attempt")
    attempt = matches[0]
    refs = attempt.get("refs") or {}
    result = refs.get("formal_result") or {}
    frozen = dependency_for_step(snapshot, step)
    versions = attempt.get("output_artifacts") or []
    if (
        attempt["status"] != AttemptState.COMPLETED
        or refs.get("kind") != "formal_orchestration_step"
        or refs.get("snapshot_digest") != task["pack_digest"]
        or refs.get("step_index") != index
        or refs.get("reference") != frozen.reference.model_dump(mode="json")
        or result.get("outcome") != "succeeded"
        or len(versions) != 1
    ):
        raise CapabilityError("Formal dependency is not an accepted step result")
    content = await read_step_output(
        repo,
        str(task["id"]),
        str(attempt["id"]),
        "formal-step:" + step.id,
        versions,
        result,
    )
    value = validate_step_outputs(step, content)
    bounded_json(value)
    return value, versions[0]


type TaskSnapshot = FormalTaskSnapshot | ConsumerPlan
type Row = dict[str, Any]


async def accepted_outputs(
    repo: WorkbenchStore, task: Row, snapshot: TaskSnapshot, before: int
) -> tuple[dict[str, Row], list[Row], set[str]]:
    """Read exact accepted artifact versions, never a newer artifact with the same name."""
    steps = orchestration_plan(snapshot)
    attempts = await repo.list_attempts(str(task["id"]))
    by_id = {str(a["id"]): a for a in attempts}
    frontier = formal_conditions.frontier(task)
    skipped = set()
    outputs_index = frontier["outputs_index"]
    outputs, artifacts = {}, []
    for index, step in enumerate(steps[:before]):
        if not formal_conditions.confirmed(task, steps, step, outputs, artifacts):
            if step.id in outputs_index or any(
                (a.get("refs") or {}).get("slot") == step.id for a in attempts
            ):
                raise CapabilityError("An excluded step has execution evidence")
            skipped.add(step.id)
            continue
        indexed = outputs_index.get(step.id)
        if indexed:
            if str(indexed.get("attempt_id")) not in by_id:
                raise CapabilityError("Missing original predecessor attempt")
            matches = [by_id[str(indexed["attempt_id"])]]
        else:
            matches = [
                a for a in attempts if (a.get("refs") or {}).get("slot") == step.id
            ]
        value, version = await accepted_step(repo, task, snapshot, index, step, matches)
        if indexed and digest(indexed) != digest(
            {"attempt_id": str(matches[0]["id"]), **version}
        ):
            raise CapabilityError("Original predecessor version changed")
        outputs[step.id] = value
        artifact = {"step_id": step.id, **version}
        artifacts.append(artifact)
        if isinstance(step, ReviewPhaseStep) and step.phase == "comparison":
            rounds = getattr(snapshot, "_review_rounds", ())
            if step.iteration < len(rounds) and (
                rounds[step.iteration]["comparison"] != artifact
                or value.get("needs_rework") is not True
            ):
                raise CapabilityError(
                    "Rework decision differs from its sealed comparison"
                )
    return outputs, artifacts, skipped


def isolation_sources(edge, earlier):
    return tuple(s.id for s in earlier) if edge else ()


def producer_isolation(attempts, slot):
    producers = [
        a
        for a in attempts
        if a["step_id"] == slot and a["status"] == AttemptState.COMPLETED
    ]
    if len(producers) != 1:
        raise CapabilityError("Review requires one completed producer")
    producer = producers[0]
    refs = producer["refs"]
    thread = refs.get("instruction_thread") or {}
    gateway = (refs.get("instruction_gateway") or {}).get("uid")
    if (
        not isinstance(thread, dict)
        or set(thread) != {"worker", "thread"}
        or not all(
            isinstance(item, str) and item.strip()
            for item in (*thread.values(), gateway)
        )
    ):
        raise CapabilityError("Missing isolated producer identity")
    return {"attempt_id": str(producer["id"]), "gateway": gateway, **thread}


def check_isolation(attempts, predecessors, refs):
    """Check the same sealed predecessor identities at dispatch and later inspection."""
    priors = [producer_isolation(attempts, name) for name in predecessors]
    identities = [
        refs.get("independent_review"),
        *refs.get("additional_isolation", []),
    ]
    worker = refs.get("instruction_thread") or {}
    if (
        identities != priors
        or any(
            len({prior[key] for prior in priors}) != len(priors)
            for key in ("gateway", "worker", "thread", "attempt_id")
        )
        or any(
            (refs.get("instruction_gateway") or {}).get("uid") == prior["gateway"]
            or worker.get("worker") == prior["worker"]
            or worker.get("thread") == prior["thread"]
            for prior in priors
        )
    ):
        raise CapabilityError("Review execution no longer matches its isolated handoff")


async def step_context(
    repo: WorkbenchStore, task: Row, attempt: Row
) -> tuple[TaskSnapshot, MethodStep, FrozenFormalMethod | ConsumerMethod, Row]:
    """Resolve the active leaf from the frozen root, not from caller-controlled refs."""
    snapshot = host_snapshot(task)
    steps = execution_steps(snapshot)
    index = int(task["current_step"])
    if not 0 <= index < len(steps):
        raise CapabilityError("Formal step cursor is outside its plan")
    step = steps[index]
    frozen = dependency_for_step(snapshot, step)
    refs = attempt.get("refs") or {}
    slot = execution_slot(snapshot, index)
    if (
        str(attempt["task_id"]) != str(task["id"])
        or refs.get("kind") != "formal_orchestration_step"
        or refs.get("slot") != slot
        or refs.get("step_index") != index
        or refs.get("snapshot_digest") != task["pack_digest"]
        or refs.get("reference") != frozen.reference.model_dump(mode="json")
        or attempt["step_id"] != slot
        or attempt["step_version"] != digest(step_identity(task, step, index))
    ):
        raise CapabilityError("Formal step Attempt differs from its pinned plan")
    if recursive_plan(snapshot):
        from app.application.workbench.formal_recursive_runtime import resolve_leaf

        call, inputs, bindings, extra = await resolve_leaf(repo, task, snapshot)
        if call["id"] != refs.get("method_call_id") or any(
            refs.get(k) != v for k, v in extra.items()
        ):
            raise CapabilityError("Formal nested Attempt changed invocation")
    else:
        outputs, artifacts, skipped = await accepted_outputs(
            repo, task, snapshot, index
        )
        if not formal_conditions.confirmed(task, steps, step, outputs, artifacts):
            raise CapabilityError("An excluded step cannot resume")
        inputs = bind_step_inputs(
            step, snapshot.arguments, outputs, skipped_steps=skipped
        )
        bindings = [a for a in artifacts if a["step_id"] in step.depends_on]
    edge = review_group(snapshot.draft.definition.procedure)
    predecessors = isolation_sources(edge, steps[:index])
    if predecessors:
        attempts = await repo.list_attempts(str(task["id"]))
        check_isolation(attempts, predecessors, refs)
    if refs.get("input_bindings") != bindings or refs.get("arguments_digest") != digest(
        inputs
    ):
        raise CapabilityError("Formal step input artifact binding changed")
    return snapshot, step, frozen, inputs


class FormalOrchestrationExecution:
    def __init__(self, stores, capabilities, *, instructions=None):
        self.instructions = instructions
        self.stores, self.capabilities = stores, capabilities

    async def drive(self, task_id: str) -> str:
        from app.application.workbench.formal_recursive_runtime import settle_ancestors

        # Each pass advances at most the declared step count. I/O never runs
        # inside the Task transaction and a pending action returns to the caller.
        for _ in range(1001):
            async with self.stores() as repo, repo.transaction():
                task = await repo.get_task(task_id, for_update=True)
                led = Ledger(repo)
                if task["state"] in TASK_TERMINAL:
                    if task["state"] in (TaskState.FAILED, TaskState.CANCELLED):
                        snapshot = host_snapshot(task)
                        if recursive_plan(snapshot):
                            await settle_ancestors(
                                repo,
                                task,
                                snapshot,
                                outcome="cancelled"
                                if task["state"] == TaskState.CANCELLED
                                else "failed",
                            )
                    return task["state"]
                from app.application.workbench.commission_control import held

                if held(task):
                    return task["state"]
                if task.get("cancel_requested_at"):
                    return (
                        await led.request_cancel(
                            task_id,
                            control="runtime",
                            owner_actor_id=str(task["owner_actor_id"]),
                        )
                    )["state"]
                if (
                    task.get("original_input", {})
                    .get("client_context", {})
                    .get("queued_behind")
                ):
                    return task["state"]
                if task["state"] == TaskState.WAITING and task.get(
                    "active_interaction_id"
                ):
                    from app.application.workbench.formal_review_rework import (
                        ADJUDICATE,
                        CHANGE_ROUTE,
                    )

                    waiting = await repo.get_interaction(
                        str(task["active_interaction_id"])
                    )
                    if waiting["kind"] in (
                        ADJUDICATE,
                        CHANGE_ROUTE,
                        "resource_permission",
                    ):
                        return task["state"]
                snapshot = host_snapshot(task)
                steps = execution_steps(snapshot)
                if task["state"] == TaskState.RECEIVED:
                    await led.transition(task_id, TaskState.VALIDATING)
                    task = await repo.get_task(task_id)
                if task["state"] == TaskState.VALIDATING:
                    try:
                        validate_plan_inputs(
                            invocation_definition(snapshot), snapshot.arguments
                        )
                    except ValueError as exc:
                        return (
                            await led.transition(
                                task_id,
                                TaskState.REJECTED,
                                reason={"code": "input_invalid", "message": str(exc)},
                            )
                        )["state"]
                    await led.transition(task_id, TaskState.QUEUED)
                    task = await repo.get_task(task_id)
                index = int(task["current_step"])
                if not 0 <= index < len(steps):
                    raise CapabilityError("Formal step cursor is outside its plan")
                step = steps[index]
                slot = execution_slot(snapshot, index)
                active = task.get("active_attempt_id")
                if active is None:
                    from app.domain.workbench.ordinary_expert import ConsumerPlan

                    if isinstance(snapshot, ConsumerPlan) and not step.artifact_guard:
                        from app.application.workbench.execution_permissions import (
                            wait_for_scope,
                        )

                        if task["state"] == TaskState.WAITING:
                            return task["state"]
                        if await wait_for_scope(
                            repo, str(task["owner_actor_id"]), task, snapshot
                        ):
                            return TaskState.WAITING
                    attempts = await repo.list_attempts(task_id)
                    if any((a.get("refs") or {}).get("slot") == slot for a in attempts):
                        return (
                            await led.transition(
                                task_id,
                                TaskState.FAILED,
                                reason={"code": "formal_step_already_settled"},
                            )
                        )["state"]
                    extra = {}
                    identity = step_identity(task, step, index)
                    if recursive_plan(snapshot):
                        from app.application.workbench.formal_recursive_runtime import (
                            execution_scopes,
                            resolve_leaf,
                        )

                        try:
                            child, arguments, bindings, extra = await resolve_leaf(
                                repo, task, snapshot, create=True
                            )
                            await execution_scopes(repo, task, snapshot)
                        except (CapabilityError, ValueError) as exc:
                            await settle_ancestors(
                                repo,
                                task,
                                snapshot,
                                outcome="rejected",
                                detail=str(exc),
                            )
                            return (
                                await led.transition(
                                    task_id,
                                    TaskState.FAILED,
                                    reason={
                                        "code": "authorization_denied",
                                        "message": str(exc),
                                    },
                                )
                            )["state"]
                    else:
                        try:
                            (
                                previous_outputs,
                                artifacts,
                                skipped,
                            ) = await accepted_outputs(
                                repo,
                                task,
                                snapshot,
                                index,
                            )
                            if step.artifact_guard:
                                decision = formal_conditions.evaluate(
                                    task, steps, step, previous_outputs, artifacts
                                )
                                await formal_conditions.record(repo, task, decision)
                                if decision["state"] == "pending":
                                    if task["state"] == TaskState.WAITING:
                                        return task["state"]
                                    return (
                                        await led.transition(
                                            task_id,
                                            TaskState.WAITING,
                                            waiting_reason="INPUT",
                                            reason={
                                                "code": "condition_pending",
                                                "step": step.id,
                                            },
                                        )
                                    )["state"]
                                if decision["state"] == "invalid":
                                    return (
                                        await led.transition(
                                            task_id,
                                            TaskState.FAILED,
                                            reason={
                                                "code": "condition_invalid",
                                                "step": step.id,
                                                "reason": decision["reason"],
                                            },
                                        )
                                    )["state"]
                                if decision["state"] == "unmet":
                                    skipped.add(step.id)
                                elif isinstance(snapshot, ConsumerPlan):
                                    from app.application.workbench.execution_permissions import (
                                        wait_for_scope,
                                    )

                                    if task[
                                        "state"
                                    ] == TaskState.WAITING or await wait_for_scope(
                                        repo,
                                        str(task["owner_actor_id"]),
                                        task,
                                        snapshot,
                                    ):
                                        return TaskState.WAITING
                            if step.id in skipped:
                                policy = task["execution_policy"]
                                next_index = index + 1
                                if next_index == len(steps):
                                    try:
                                        exported = export_outputs(
                                            invocation_definition(snapshot),
                                            previous_outputs,
                                            skipped_steps=skipped,
                                        )
                                        bounded_json(exported)
                                    except ValueError as exc:
                                        await repo.cas_task(
                                            task_id,
                                            expected_version=task["state_version"],
                                            execution_policy=policy,
                                        )
                                        return (
                                            await led.transition(
                                                task_id,
                                                TaskState.FAILED,
                                                reason={
                                                    "code": "export_validation_failed",
                                                    "message": str(exc)[:500],
                                                },
                                            )
                                        )["state"]
                                    from app.domain.workbench.ordinary_expert import (
                                        ConsumerPlan,
                                    )

                                    v0 = evaluate_v0_checks(
                                        invocation_definition(snapshot),
                                        snapshot.arguments,
                                        exported,
                                        authorized_materials=[
                                            str(m.material_id)
                                            for m in snapshot.materials.values()
                                        ]
                                        if isinstance(snapshot, ConsumerPlan)
                                        else None,
                                    )
                                    bad_v0 = [r for r in v0 if not r.passed]
                                    await repo.cas_task(
                                        task_id,
                                        expected_version=task["state_version"],
                                        execution_policy=policy,
                                    )
                                    if bad_v0:
                                        return (
                                            await led.transition(
                                                task_id,
                                                TaskState.FAILED,
                                                reason={
                                                    "code": "v0_validation_failed",
                                                    "message": "; ".join(
                                                        f"{r.promise_id}:{r.detail}"
                                                        for r in bad_v0
                                                    )[:500],
                                                },
                                            )
                                        )["state"]
                                    if task["state"] == TaskState.QUEUED:
                                        await led.transition(task_id, TaskState.RUNNING)
                                    if attempts:
                                        last_att = attempts[-1]
                                        await repo.update_attempt(
                                            str(last_att["id"]),
                                            refs={
                                                **(last_att.get("refs") or {}),
                                                "formal_exports": {
                                                    "outputs": exported,
                                                    "outputs_digest": digest(exported),
                                                },
                                            },
                                        )
                                    if isinstance(snapshot, ConsumerPlan):
                                        final = await repo.put_artifact(
                                            task_id=task_id,
                                            attempt_id=str(attempts[-1]["id"])
                                            if attempts
                                            else None,
                                            name="expert_delivery",
                                            kind="handback",
                                            content=exported,
                                        )
                                        return (
                                            await led.transition(
                                                task_id,
                                                TaskState.SUCCEEDED,
                                                terminal_result_ref=final["id"],
                                            )
                                        )["state"]
                                    return (
                                        await led.transition(
                                            task_id, TaskState.SUCCEEDED
                                        )
                                    )["state"]
                                await repo.cas_task(
                                    task_id,
                                    expected_version=task["state_version"],
                                    current_step=next_index,
                                    execution_policy=policy,
                                )
                                continue
                            arguments = bind_step_inputs(
                                step,
                                snapshot.arguments,
                                previous_outputs,
                                skipped_steps=skipped,
                            )
                            edge = review_group(snapshot.draft.definition.procedure)
                            priors = [
                                producer_isolation(attempts, name)
                                for name in isolation_sources(edge, steps[:index])
                                if name not in skipped
                            ]
                            if priors:
                                extra["independent_review"] = priors[0]
                                if len(priors) > 1:
                                    extra["additional_isolation"] = priors[1:]
                        except (ValueError, CapabilityError) as exc:
                            return (
                                await led.transition(
                                    task_id,
                                    TaskState.FAILED,
                                    reason={
                                        "code": "invalid_predecessor",
                                        "message": str(exc),
                                    },
                                )
                            )["state"]
                        bindings = [
                            a for a in artifacts if a["step_id"] in step.depends_on
                        ]
                        root = await root_call(repo, task)
                        child = await repo.add_call(
                            {
                                "id": str(uuid.uuid4()),
                                "owner_actor_id": str(task["owner_actor_id"]),
                                "session_id": str(task["session_id"]),
                                "task_id": task_id,
                                "parent_call_id": root["id"],
                                "kind": "method",
                                "origin": "method",
                                "call_key": step_call_key(task_id, step.id),
                                "digest": digest(identity),
                                "status": "created",
                                "detail": identity,
                            }
                        )
                        if (
                            child["digest"] != digest(identity)
                            or child["parent_call_id"] != root["id"]
                        ):
                            raise CapabilityError(
                                "Formal child method identity changed"
                            )
                    instruction_meta = {}
                    reserve = Decimal(0)
                    frozen = dependency_for_step(snapshot, step)
                    if frozen.draft.source and frozen.draft.source.is_instruction:
                        from app.domain.workbench.models import Budget

                        try:
                            caps = (
                                self.capabilities(repo) if self.capabilities else None
                            )
                            if not caps or not caps.instruction_service:
                                raise CapabilityError(
                                    "Isolated instruction execution is unavailable"
                                )
                            owner = str(task["owner_actor_id"])
                            svc = await caps.instruction_service(
                                caps.formal_sources, owner
                            )
                            from app.application.workbench.instruction_leaf import (
                                leaf_quote,
                            )

                            quote = await leaf_quote(svc, owner, task, snapshot)
                            reserve = Decimal(quote["maximum"])
                            if reserve > (
                                await repo.commission_budget(str(task["id"]))
                            ).available(Budget.model_validate(task["budget"])):
                                raise CapabilityError(
                                    "Insufficient remaining case budget for this instruction"
                                )
                            edge = review_group(snapshot.draft.definition.procedure)
                            member = (
                                step.role if isinstance(step, ReviewPhaseStep) else slot
                            )
                            instruction_meta = {
                                **(
                                    {"review_member": member}
                                    if edge
                                    and member in (edge.reviewer, *edge.producers[1:])
                                    else {}
                                ),
                                "review_phase": instruction_phase(snapshot, step, slot),
                                "instruction_unit": {
                                    "pending": True,
                                    "scope": "attempt",
                                },
                                "instruction_quote": quote,
                                "model": quote["model"],
                                "model_provider": quote["provider"],
                            }
                        except (CapabilityError, ValueError) as exc:
                            await repo.update_call(
                                str(task["owner_actor_id"]),
                                child["id"],
                                "failed",
                                {**child["detail"], "error": str(exc)},
                            )
                            if recursive_plan(snapshot):
                                await settle_ancestors(
                                    repo,
                                    task,
                                    snapshot,
                                    outcome="failed",
                                    detail=str(exc),
                                )
                            return (
                                await led.transition(
                                    task_id,
                                    TaskState.FAILED,
                                    reason={
                                        "code": "instruction_unavailable",
                                        "message": str(exc),
                                    },
                                )
                            )["state"]
                    if isinstance(step, ReviewPhaseStep):
                        extra["logical_role"] = [step.role]
                        first = await repo.call_by_key(
                            str(task["owner_actor_id"]),
                            str(task["session_id"]),
                            step_call_key(
                                task_id,
                                step.role
                                if step.phase == "revision"
                                else review_stage_id(step.role, "blind"),
                            ),
                        )
                        if not first:
                            raise CapabilityError("Original role assignment is missing")
                        extra["logical_child_call_id"] = first["id"]
                    opened = await led.open_attempt(
                        task_id,
                        step_id=slot,
                        human_role="not_required",
                        ai_role=instruction_role(instruction_meta["review_phase"])
                        if instruction_meta
                        else NO_AI,
                        reserve=reserve,
                        input_artifact_versions=bindings,
                        step_version=digest(identity),
                        meta={
                            "kind": "formal_orchestration_step",
                            "snapshot_digest": task["pack_digest"],
                            "slot": slot,
                            "step_index": index,
                            "reference": step.candidates[0].model_dump(mode="json"),
                            "method_call_id": child["id"],
                            "arguments_digest": digest(arguments),
                            "input_bindings": bindings,
                            **extra,
                            **instruction_meta,
                        },
                    )
                    from app.application.workbench.delegation_receipts import assign

                    active = opened["attempt_id"]
                    await assign(
                        repo,
                        task,
                        child,
                        str(active),
                        step,
                        frozen.reference,
                        frozen.draft.definition,
                        arguments,
                        bindings,
                        role_call=extra,
                    )
                    await led.attempt_transition(str(active), AttemptState.RUNNING)
                    task = await repo.get_task(task_id)
                attempt = await repo.get_attempt(str(active), for_update=True)
                await step_context(repo, task, attempt)
                call_id = (attempt.get("refs") or {}).get("capability_call_id")
                owner = str(task["owner_actor_id"])
            if call_id is None:
                try:
                    if self.capabilities is None:
                        raise CapabilityError("Formal execution service is unavailable")
                    async with self.stores() as repo:
                        call = await self.capabilities(repo).host_calls.request(
                            owner, task_id, str(active)
                        )
                    call_id = call["id"]
                except (CapabilityError, ValueError) as exc:
                    return await self.finish(
                        task_id,
                        str(active),
                        "rejected",
                        rejection_code="authorization_denied",
                        detail=str(exc),
                    )
            async with self.stores() as repo:
                await repo.recover_calls(owner, str(task["session_id"]))
                call = await repo.capability_call(owner, call_id)
                task = await repo.get_task(task_id)
                attempt = await repo.get_attempt(str(active))
                if attempt["status"] in ATTEMPT_TERMINAL or str(
                    task.get("active_attempt_id")
                ) != str(active):
                    # Another driver already settled this observed receipt.
                    # The next pass owns the new step, never this stale Attempt.
                    return task["state"]
                validate_host_call(task, attempt, call)
                status = call["status"]
                instruction_ready = (
                    status == "dispatching"
                    and call["detail"].get("execution_kind") == "formal_instruction"
                    and self.instructions is not None
                )
                if task["state"] in TASK_TERMINAL or (
                    status in ("pending_dispatch", "dispatching")
                    and not instruction_ready
                ):
                    return task["state"]
                if status == "succeeded":
                    _, step, frozen, step_inputs = await step_context(
                        repo, task, attempt
                    )
            outputs = None
            if status == "succeeded":
                try:
                    outputs = validate_step_outputs(
                        step,
                        fixed_step_outputs(
                            frozen.draft, call["detail"].get("result") or {}
                        ),
                    )
                    bounded_json(outputs)
                    leaf_v0 = evaluate_v0_checks(
                        frozen.draft.definition, step_inputs, outputs
                    )
                    failed_leaf_v0 = [r for r in leaf_v0 if not r.passed]
                    if failed_leaf_v0:
                        raise ValueError(
                            "v0_validation_failed: "
                            + "; ".join(
                                f"{r.promise_id}:{r.detail}" for r in failed_leaf_v0
                            )
                        )
                except (ValueError, TypeError, RecursionError) as exc:
                    return await self.finish(
                        task_id,
                        str(active),
                        "failed",
                        detail=str(exc),
                        observed=call,
                    )
            if status == "awaiting_approval":
                denial = await self.pending_denial(task_id, str(active), call_id)
                if denial is not None:
                    return await self.finish(
                        task_id,
                        str(active),
                        "rejected",
                        rejection_code="authorization_denied",
                        detail=denial[1],
                        observed=denial[0],
                    )
                return task["state"]
            if instruction_ready:
                # The model round trip must not occupy the polling repository connection.
                assert self.instructions is not None
                await self.instructions.drive(task_id, leaf_attempt_id=str(active))
                async with self.stores() as repo:
                    after = await repo.capability_call(owner, call_id)
                    if after["status"] == "dispatching":
                        return (await repo.get_task(task_id))["state"]
                continue
            outcome = (
                "succeeded"
                if status == "succeeded"
                else "rejected"
                if status == "declined"
                else "unknown"
                if status == "unknown"
                else "failed"
            )
            state = await self.finish(
                task_id,
                str(active),
                outcome,
                outputs=outputs,
                detail=str((call["detail"].get("result") or {}).get("message") or "")
                if outcome == "unknown"
                else "Approval expired without an answer"
                if status == "expired"
                else "",
                rejection_code="approval_denied" if outcome == "rejected" else None,
                observed=call,
            )
            if state in TASK_TERMINAL or state == TaskState.WAITING:
                return state
        raise CapabilityError("Formal step expansion exceeded its bound")

    async def pending_denial(
        self, task_id: str, attempt_id: str, call_id: str
    ) -> tuple[Row, str] | None:
        """Expire invalid authority only while the exact action is undispatched."""

        grants = {}
        if self.capabilities is not None:
            async with self.stores() as reader:
                grants = await self.capabilities(
                    reader
                ).formal_sources.registry.task_grants(task_id)
        async with self.stores() as repo, repo.transaction():
            task = await repo.get_task(task_id, for_update=True)
            if (
                task["state"] in TASK_TERMINAL
                or str(task.get("active_attempt_id")) != attempt_id
            ):
                return None
            owner = str(task["owner_actor_id"])
            call = await repo.capability_call(owner, call_id, lock=True)
            if call["status"] != "awaiting_approval" or str(
                task.get("active_interaction_id")
            ) != str(call["interaction_id"]):
                return None
            try:
                if self.capabilities is None:
                    raise CapabilityError("Formal execution service is unavailable")
                await self.capabilities(repo).host_calls.context(
                    owner, task_id, attempt_id, grants=grants
                )
            except (CapabilityError, ValueError) as exc:
                await repo.cancel_pending_interactions(
                    task_id=task_id, reason="formal dependency authority unavailable"
                )
                await repo.update_call(owner, call_id, "expired", call["detail"])
                return {**call, "status": "expired"}, str(exc)
            return None

    async def finish(
        self,
        task_id: str,
        attempt_id: str,
        outcome: Literal["succeeded", "failed", "unknown", "rejected"],
        *,
        outputs: Row | None = None,
        rejection_code: str | None = None,
        detail: str = "",
        observed: Row | None = None,
    ) -> str:
        async with self.stores() as repo, repo.transaction():
            task = await repo.get_task(task_id, for_update=True)
            attempt = await repo.get_attempt(attempt_id, for_update=True)
            if task["state"] in TASK_TERMINAL or attempt["status"] in ATTEMPT_TERMINAL:
                return task["state"]
            if str(task.get("active_attempt_id")) != attempt_id:
                raise CapabilityError("Formal step is no longer active")
            snapshot, step, _, _ = await step_context(repo, task, attempt)
            refs = attempt.get("refs") or {}
            linked = refs.get("capability_call_id")
            if observed is not None:
                if linked != observed["id"]:
                    raise CapabilityError("Formal step result changed invocation")
                current = await repo.capability_call(
                    str(task["owner_actor_id"]), linked, lock=True
                )
                validate_host_call(task, attempt, current)
                if current["status"] != observed["status"] or digest(
                    current["detail"].get("result")
                ) != digest(observed["detail"].get("result")):
                    return task["state"]
            elif linked:
                return task["state"]
            led = Ledger(repo)
            if task["state"] == TaskState.WAITING:
                await repo.cancel_pending_interactions(
                    task_id=task_id, reason="formal step settled"
                )
                await led.transition(
                    task_id, TaskState.QUEUED, active_interaction_id=None
                )
                task = await repo.get_task(task_id)
            if task["state"] == TaskState.QUEUED:
                await led.transition(task_id, TaskState.RUNNING)
            if attempt["status"] == AttemptState.SUSPENDED:
                await led.attempt_transition(attempt_id, AttemptState.RUNNING)
            result = {
                "outcome": outcome,
                "rejection_code": rejection_code,
                "detail": detail[:2000],
                "outputs": outputs or {},
                "outputs_digest": digest(outputs or {}),
            }
            versions = []
            if outcome == "succeeded":
                name = (
                    "formal-step:" + step.id
                    if not recursive_plan(snapshot)
                    else node_artifact(refs["path"])
                )
                versions = [
                    await save_step_output(repo, task_id, attempt_id, name, outputs)
                ]
            await repo.update_attempt(
                attempt_id, refs={**refs, "formal_result": result}
            )
            await led.attempt_transition(
                attempt_id,
                AttemptState.COMPLETED
                if outcome == "succeeded"
                else AttemptState.FAILED,
                failure_code=rejection_code
                or (None if outcome == "succeeded" else outcome),
                retryable=False,
                output_artifacts=versions,
            )
            child = await repo.call_by_key(
                str(task["owner_actor_id"]),
                str(task["session_id"]),
                step_call_key(task_id, step.id)
                if not recursive_plan(snapshot)
                else node_key(task_id, refs["path"]),
            )
            if child is None or child["id"] != refs.get("method_call_id"):
                raise CapabilityError("Formal child method is missing")
            await repo.update_call(
                str(task["owner_actor_id"]),
                child["id"],
                "succeeded"
                if outcome == "succeeded"
                else "unknown"
                if outcome == "unknown"
                else "failed",
                {
                    **child["detail"],
                    "result": result,
                    **(
                        {
                            "output_artifact": versions[0],
                            "execution_attempt_id": attempt_id,
                        }
                        if recursive_plan(snapshot) and versions
                        else {}
                    ),
                },
            )
            task = await repo.get_task(task_id)
            if outcome != "succeeded":
                if recursive_plan(snapshot):
                    from app.application.workbench.formal_recursive_runtime import (
                        settle_ancestors,
                    )

                    await settle_ancestors(
                        repo, task, snapshot, outcome=outcome, detail=detail
                    )
                return (
                    await led.transition(
                        task_id,
                        TaskState.FAILED,
                        reason={
                            "code": rejection_code or outcome,
                            "message": detail[:500],
                        },
                    )
                )["state"]
            index = int(task["current_step"]) + 1
            if isinstance(step, ReviewPhaseStep) and step.phase == "comparison":
                from app.application.workbench.formal_review_rework import (
                    after_comparison,
                )

                decision = await after_comparison(
                    repo, led, task, snapshot, step, outputs, self.capabilities
                )
                if decision is not None:
                    return decision
            exports = None
            if recursive_plan(snapshot):
                from app.application.workbench.formal_recursive_runtime import (
                    settle_ancestors,
                )

                try:
                    exports = await settle_ancestors(
                        repo, task, snapshot, outcome="succeeded"
                    )
                except (ValueError, CapabilityError) as exc:
                    err_code = (
                        "v0_validation_failed"
                        if str(exc).startswith("v0_validation_failed:")
                        else "export_validation_failed"
                    )
                    await settle_ancestors(
                        repo, task, snapshot, outcome="failed", detail=str(exc)
                    )
                    return (
                        await led.transition(
                            task_id,
                            TaskState.FAILED,
                            reason={"code": err_code, "message": str(exc)[:500]},
                        )
                    )["state"]
                if exports is not None and index != len(execution_steps(snapshot)):
                    raise CapabilityError(
                        "Formal root returned before all leaf attempts"
                    )
            elif index == len(orchestration_plan(snapshot)):
                accepted, _, skipped_done = await accepted_outputs(
                    repo, task, snapshot, index
                )
                try:
                    exported = export_outputs(
                        invocation_definition(snapshot),
                        accepted,
                        skipped_steps=skipped_done,
                    )
                    bounded_json(exported)
                except ValueError as exc:
                    return (
                        await led.transition(
                            task_id,
                            TaskState.FAILED,
                            reason={
                                "code": "export_validation_failed",
                                "message": str(exc)[:500],
                            },
                        )
                    )["state"]
                from app.domain.workbench.ordinary_expert import ConsumerPlan

                root_v0 = evaluate_v0_checks(
                    invocation_definition(snapshot),
                    snapshot.arguments,
                    exported,
                    authorized_materials=[
                        str(m.material_id) for m in snapshot.materials.values()
                    ]
                    if isinstance(snapshot, ConsumerPlan)
                    else None,
                )
                bad_root_v0 = [r for r in root_v0 if not r.passed]
                if bad_root_v0:
                    return (
                        await led.transition(
                            task_id,
                            TaskState.FAILED,
                            reason={
                                "code": "v0_validation_failed",
                                "checks": [asdict(r) for r in root_v0],
                                "message": "; ".join(
                                    f"{r.promise_id}:{r.detail}" for r in bad_root_v0
                                )[:500],
                            },
                        )
                    )["state"]
                exports = {"outputs": exported, "outputs_digest": digest(exported)}
            if exports is not None:
                extra_refs = (
                    {"v0_checks": [asdict(r) for r in root_v0]}
                    if not recursive_plan(snapshot) and root_v0
                    else {}
                )
                await repo.update_attempt(
                    attempt_id,
                    refs={
                        **refs,
                        "formal_result": result,
                        "formal_exports": exports,
                        **extra_refs,
                    },
                )
                from app.domain.workbench.ordinary_expert import ConsumerPlan

                if isinstance(snapshot, ConsumerPlan):
                    final = await repo.put_artifact(
                        task_id=task_id,
                        attempt_id=attempt_id,
                        name="expert_delivery",
                        kind="handback",
                        content=exports["outputs"],
                    )
                    return (
                        await led.transition(
                            task_id,
                            TaskState.SUCCEEDED,
                            terminal_result_ref=final["id"],
                        )
                    )["state"]
                return (await led.transition(task_id, TaskState.SUCCEEDED))["state"]
            policy_updates = {}
            if (
                not recursive_plan(snapshot)
                and getattr(
                    invocation_definition(snapshot).procedure,
                    "has_artifact_guard",
                    False,
                )
                and versions
            ):
                frontier = formal_conditions.frontier(task)
                frontier["outputs_index"][step.id] = {
                    "attempt_id": str(attempt_id),
                    **versions[0],
                }
                policy = dict(task.get("execution_policy") or {})
                policy["formal_frontier"] = frontier
                policy_updates["execution_policy"] = policy
            await repo.cas_task(
                task_id,
                expected_version=task["state_version"],
                current_step=index,
                **policy_updates,
            )
            return (await led.transition(task_id, TaskState.QUEUED))["state"]
