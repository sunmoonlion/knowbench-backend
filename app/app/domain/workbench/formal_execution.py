"""Formal task snapshots and deterministic evaluation; no legacy pack translation.

Expected answers belong to the test runner, never this execution snapshot or a
tool's arguments. The snapshot grants no permission and carries no credentials.
"""

from dataclasses import dataclass
from typing import Any, Literal, overload
from uuid import UUID

from pydantic import Field, PrivateAttr, model_validator

from app.domain.workbench.bounded_turn import BOUNDED_TURNS
from app.domain.workbench.capabilities import digest
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodDraft,
    FormalMethodSource,
    FrozenFormalMethod,
)
from app.domain.workbench.formal_method_execution_generated import (
    ModelProbeLimits,
    ProgramExcerpt,
    TrialModels,
    bounded_json,
)
from app.domain.workbench.formal_method_generated import (
    MethodRef,
    Orchestration,
    Strict,
    ToolProcedure,
)
from app.domain.workbench.ordinary_expert import (
    ORDINARY_SOURCE,
    ConsumerMethod,
    ConsumerPlan,
)
from app.domain.workbench.program_inbox import OriginalPin
from app.domain.workbench.source_tasks import PROGRAM_TASKS

DIRECT_TASK_SOURCES = (*PROGRAM_TASKS, *BOUNDED_TURNS)
FORMAL_RUNTIME = "knowlab/formal-method-execution/v1"
FORMAL_SOURCE = "formal-test"


class IncubationBinding(Strict):
    reference: MethodRef
    listing_id: UUID
    source: FormalMethodSource


def same_implementation(original, local):
    # An installed Skill's source URI contains the account-local asset ID.
    return (
        original.kind == local.kind
        and original.kind in ("mcp", "a2a", "skill_script")
        and original.version == local.version
        and original.digest == local.digest
        and original.entry == local.entry
        and original.lookup == local.lookup
        and local.asset_id is not None
        and (
            original.source == local.source
            if original.kind in ("mcp", "a2a")
            else local.source == "skill:" + str(local.asset_id)
        )
    )


class FormalTaskSnapshot(Strict):
    runtime_contract: Literal["knowlab/formal-method-execution/v1"]
    run_id: UUID
    case_id: str = Field(min_length=1, max_length=64)
    repetition: int = Field(strict=True, ge=1, le=10)
    request_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    method_id: UUID
    draft: FormalMethodDraft
    arguments: dict[str, Any]
    originals: tuple[OriginalPin, ...] = Field(
        default=(), max_length=7, exclude_if=lambda value: not value
    )
    definition_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    dependencies: tuple[FrozenFormalMethod, ...] = Field(
        default=(), max_length=1000, exclude_if=lambda value: not value
    )
    bindings: tuple[IncubationBinding, ...] = Field(
        default=(), max_length=1000, exclude_if=lambda value: not value
    )
    caller: Literal["host", "model"] = Field(
        default="host", exclude_if=lambda value: value == "host"
    )
    program_excerpt: ProgramExcerpt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model_prompt: str | None = Field(
        default=None,
        min_length=1,
        max_length=4000,
        exclude_if=lambda value: value is None,
    )
    models: TrialModels | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model_probe: ModelProbeLimits | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    _review_rounds: tuple[dict, ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def pinned(self):
        if self.originals and (
            self.caller != "host"
            or self.dependencies
            or not isinstance(self.draft.definition.procedure, ToolProcedure)
            or not self.draft.source
            or self.draft.source.kind != "registered_script"
            or [o.target.call_id for o in self.originals]
            != sorted({o.target.call_id for o in self.originals})
        ):
            raise ValueError("Invalid original assignment for a formal program trial")
        dependencies = {
            (f.reference.method_id, f.reference.version): f for f in self.dependencies
        }
        seen = set()
        for binding in self.bindings:
            original = dependencies.get(
                (binding.reference.method_id, binding.reference.version)
            )
            if (
                not original
                or original.reference != binding.reference
                or original.visibility != "public"
                or original.draft.source is None
                or binding.reference in seen
                or not same_implementation(original.draft.source, binding.source)
                or binding.source.license_basis == "pending"
            ):
                raise ValueError("Invalid cross-author execution binding")
            seen.add(binding.reference)
        if self.definition_digest != self.draft.definition.digest():
            raise ValueError("Formal definition digest changed")
        if self.caller not in self.draft.allowed_callers:
            raise ValueError("The candidate does not allow this caller")
        procedure = self.draft.definition.procedure
        extraction = (
            isinstance(procedure, ToolProcedure) and procedure.program_extraction
        )
        if bool(extraction) != bool(self.program_excerpt):
            raise ValueError("The program receipt must match the approved procedure")
        if self.program_excerpt:
            if self.model_prompt is not None or self.model_probe is None:
                raise ValueError("Only the approved program may direct extraction")
            probe_procedure(self)
        elif self.caller == "model":
            if self.model_prompt is None or self.model_probe is None:
                raise ValueError("Model cases require a bounded caller probe")
        elif self.model_prompt is not None or self.model_probe is not None:
            raise ValueError("Host cases cannot contain model probe inputs")
        if isinstance(self.draft.definition.procedure, Orchestration):
            orchestration_plan(self)
        elif self.dependencies:
            raise ValueError("Direct methods cannot contain dependency snapshots")
        return self

    @property
    def uses_probe(self) -> bool:
        return self.caller == "model" or self.program_excerpt is not None

    @property
    def driver(self):
        return "model" if self.uses_probe else "host"

    def matches_originals(self, execution):
        refs = execution.files_for(self.case_id, self.repetition)
        return [(o.target.call_id, o.basis) for o in self.originals] == sorted(
            (ref.call_id, ref.basis) for ref in refs
        )

    def execution_source(self, frozen):
        return next(
            (b.source for b in self.bindings if b.reference == frozen.reference),
            frozen.draft.source,
        )

    def document(self) -> dict:
        return self.model_dump(mode="json", by_alias=True)


def is_formal(task: dict) -> bool:
    return task.get("pack_source") in (FORMAL_SOURCE, ORDINARY_SOURCE) or (
        isinstance(task.get("pack_snapshot"), dict)
        and task["pack_snapshot"].get("runtime_contract") == FORMAL_RUNTIME
    )


def is_formal_model(task: dict) -> bool:
    raw = task.get("pack_snapshot") or {}
    return is_formal(task) and (
        raw.get("caller") == "model" or raw.get("program_excerpt") is not None
    )


def is_formal_host(task: dict) -> bool:
    return is_formal(task) and not is_formal_model(task)


def allows_instruction_turn(task: dict) -> bool:
    return task.get("pack_source") in (*BOUNDED_TURNS, FORMAL_SOURCE, ORDINARY_SOURCE)


def uses_host_driver(task: dict) -> bool:
    return task.get("pack_source") in DIRECT_TASK_SOURCES or is_formal_host(task)


def recursive_plan(snapshot: FormalTaskSnapshot | ConsumerPlan) -> bool:
    return any(
        isinstance(f.draft.definition.procedure, Orchestration)
        for f in snapshot.dependencies
    )


def invocation_definition(snapshot: FormalTaskSnapshot | ConsumerPlan):
    from app.domain.workbench.formal_method_plan_generated import select_plan

    return select_plan(
        snapshot.draft.definition,
        snapshot.arguments,
        revisions=len(getattr(snapshot, "_review_rounds", ())),
    )


def _is_guarded_flat_plan(
    snapshot: FormalTaskSnapshot | ConsumerPlan, procedure: Orchestration
) -> bool:
    return procedure.has_artifact_guard and not recursive_plan(snapshot)


def expanded_plan(snapshot: FormalTaskSnapshot | ConsumerPlan):
    from app.domain.workbench.formal_method_compiler_generated import FrozenMethod
    from app.domain.workbench.formal_method_plan_generated import (
        ExpandedPlan,
        PlanNode,
        expand_unique_plan,
        implementation_kind,
        topological_envelope_steps,
        verify_envelope_graph,
    )

    defn = invocation_definition(snapshot)
    resolved = {
        (f.reference.method_id, f.reference.version): FrozenMethod(
            f.reference, f.draft.definition
        )
        for f in snapshot.dependencies
    }
    if isinstance(defn.procedure, Orchestration) and _is_guarded_flat_plan(
        snapshot, defn.procedure
    ):
        verify_envelope_graph(snapshot.method_id, defn, resolved)
        steps = topological_envelope_steps(defn.procedure)
        nodes = []
        refs = {}
        for step in steps:
            ref = step.candidates[0]
            child = resolved[(ref.method_id, ref.version)]
            refs[(ref.method_id, ref.version)] = ref
            nodes.append(
                PlanNode(
                    path=(step.id,),
                    parent_path=(),
                    step=step,
                    reference=ref,
                    definition=child.definition,
                    kind=implementation_kind(child.definition.procedure.kind),
                )
            )
        return ExpandedPlan(
            nodes=tuple(nodes),
            dependencies=tuple(
                refs[k] for k in sorted(refs, key=lambda item: (str(item[0]), item[1]))
            ),
            method_kind=implementation_kind(defn.procedure.kind),
            depth=2,
            expansions=1 + len(nodes),
            steps=len(nodes),
        )
    return expand_unique_plan(snapshot.method_id, defn, resolved)


def orchestration_plan(snapshot: FormalTaskSnapshot | ConsumerPlan):
    """Validate the complete pinned closure; execution expands only reached nodes."""
    from app.domain.workbench.formal_method_plan_generated import (
        topological_envelope_steps,
        unique_plan,
    )

    defn = invocation_definition(snapshot)
    if isinstance(snapshot, ConsumerPlan):
        if isinstance(defn.procedure, Orchestration) and _is_guarded_flat_plan(
            snapshot, defn.procedure
        ):
            return topological_envelope_steps(defn.procedure)
        return unique_plan(defn)
    if snapshot.caller != "host" or snapshot.draft.allowed_callers != ("host",):
        raise ValueError("Formal orchestration currently supports the host caller only")
    refs = [
        (f.reference.method_id, f.reference.version, f.reference.digest)
        for f in snapshot.dependencies
    ]
    if len(set(refs)) != len(refs):
        raise ValueError("Formal orchestration requires unique frozen dependency pins")
    for frozen in snapshot.dependencies:
        if "host" not in frozen.draft.allowed_callers:
            raise ValueError("Formal dependency must allow the host caller")
        if isinstance(frozen.draft.definition.procedure, ToolProcedure):
            if frozen.draft.source and frozen.draft.source.is_instruction:
                if (
                    frozen.visibility != "private"
                    or frozen.draft.definition.procedure.max_model_turns != 1
                    or frozen.draft.allowed_callers != ("host",)
                ):
                    raise ValueError(
                        "Instruction leaves require a private host-only single-turn method"
                    )
            else:
                direct_procedure(frozen.draft, caller="host")
        elif frozen.draft.allowed_callers != ("host",):
            raise ValueError("Formal orchestration dependencies must be host-only")
    plan = expanded_plan(snapshot)
    wanted = {
        (n.reference.method_id, n.reference.version, n.reference.digest)
        for n in plan.nodes
    }
    if set(refs) != wanted:
        raise ValueError(
            "Formal orchestration requires the exact frozen dependency closure"
        )
    if isinstance(defn.procedure, Orchestration) and _is_guarded_flat_plan(
        snapshot, defn.procedure
    ):
        return topological_envelope_steps(defn.procedure)
    return unique_plan(defn)


def execution_steps(snapshot: FormalTaskSnapshot | ConsumerPlan):
    return tuple(node.step for node in expanded_plan(snapshot).leaf_nodes)


def plan_slot(path, *, nested):
    from app.domain.workbench.formal_recursive import node_slot

    return node_slot(path) if nested else path[0]


def execution_slot(snapshot: FormalTaskSnapshot | ConsumerPlan, index: int) -> str:
    node = expanded_plan(snapshot).leaf_nodes[index]
    return plan_slot(node.path, nested=recursive_plan(snapshot))


@overload
def dependency_for_step(snapshot: FormalTaskSnapshot, step) -> FrozenFormalMethod: ...


@overload
def dependency_for_step(snapshot: ConsumerPlan, step) -> ConsumerMethod: ...


def dependency_for_step(snapshot: FormalTaskSnapshot | ConsumerPlan, step):
    return next(f for f in snapshot.dependencies if f.reference == step.candidates[0])


def snapshot_for_task(task: dict) -> FormalTaskSnapshot:
    if task.get("pack_source") != FORMAL_SOURCE:
        raise ValueError("Formal execution requires its own candidate identity")
    snapshot = FormalTaskSnapshot.model_validate(task.get("pack_snapshot"))
    if task.get("pack_digest") != digest(snapshot.document()):
        raise ValueError("Formal task snapshot changed")
    snapshot._review_rounds = tuple(
        (task.get("execution_policy") or {}).get("formal_review_rounds", ())
    )
    return snapshot


def host_snapshot(task):
    if task.get("pack_source") != ORDINARY_SOURCE:
        return snapshot_for_task(task)
    snapshot = ConsumerPlan.model_validate(task.get("pack_snapshot"))
    if task["pack_digest"] != snapshot.task_columns()["pack_digest"]:
        raise ValueError("Ordinary execution snapshot changed")
    snapshot._review_rounds = tuple(
        (task.get("execution_policy") or {}).get("formal_review_rounds", ())
    )
    return snapshot


@dataclass(frozen=True)
class PinnedFormalMethod:
    snapshot: FormalTaskSnapshot
    version: str

    def task_columns(self) -> dict:
        document = self.snapshot.document()
        return {
            "pack_source": FORMAL_SOURCE,
            "pack_digest": digest(document),
            "pack_snapshot": document,
        }


def direct_tool_procedure(draft: FormalMethodDraft) -> ToolProcedure:
    procedure = draft.definition.procedure
    if (
        not isinstance(procedure, ToolProcedure)
        or procedure.implementation.kind
        not in ("mcp", "a2a", "skill_script", "registered_script", "service_function")
        or procedure.max_model_turns != 0
    ):
        raise ValueError(
            "Execution requires a zero-turn MCP, script or service function"
        )
    return procedure


def direct_procedure(
    draft: FormalMethodDraft, *, caller: str = "host"
) -> ToolProcedure:
    procedure = direct_tool_procedure(draft)
    if (
        procedure.implementation.kind
        in (
            "a2a",
            "skill_script",
            "registered_script",
            "service_function",
        )
        and not (
            procedure.implementation.kind == "service_function"
            and procedure.implementation.source == "knowbase"
            and procedure.implementation.entry == "read_method_input"
        )
        and (caller != "host" or draft.allowed_callers != ("host",))
    ):
        raise ValueError("This implementation requires host execution")
    if caller not in {"host", "model"} or caller not in draft.allowed_callers:
        raise ValueError("Formal method does not allow this caller")
    return procedure


def probe_procedure(snapshot: FormalTaskSnapshot) -> ToolProcedure:
    if snapshot.program_excerpt is None:
        if snapshot.caller != "model":
            raise ValueError("A model probe requires a model case")
        return direct_procedure(snapshot.draft, caller="model")
    procedure = snapshot.draft.definition.procedure
    if (
        snapshot.draft.allowed_callers != ("host",)
        or snapshot.caller != "host"
        or not isinstance(procedure, ToolProcedure)
        or not procedure.program_extraction
    ):
        raise ValueError("The host did not approve program extraction")
    validate_values(
        procedure.program_extraction.locked(procedure.inputs), snapshot.arguments
    )
    return procedure


def validate_values(slots: dict, values: Any) -> dict:
    if not isinstance(values, dict) or set(values) - set(slots):
        raise ValueError("Values must name only declared method slots")
    for name, slot in slots.items():
        if name not in values:
            if slot.required or slot.on_missing != "omit":
                raise ValueError(f"Missing method value: {name}")
        elif not slot.accepts(values[name]):
            raise ValueError(f"Method value does not match its schema: {name}")
    return values


def structured_outputs(draft: FormalMethodDraft, result: dict) -> dict:
    procedure = draft.definition.procedure
    if not isinstance(procedure, ToolProcedure) or not procedure.program_extraction:
        procedure = direct_tool_procedure(draft)
    if result.get("isError"):
        raise ValueError("The method implementation reported an execution error")
    if procedure.implementation.kind in ("skill_script", "registered_script"):
        from app.domain.workbench.script_io import script_outputs

        values = script_outputs(result)
    else:
        values = result.get("structuredContent")
    try:
        bounded_json(values)
    except RecursionError as exc:
        raise ValueError("Formal output exceeds JSON nesting limits") from exc
    return validate_values(procedure.outputs, values)


def fixed_step_outputs(draft: FormalMethodDraft, result: dict) -> dict:
    procedure = draft.definition.procedure
    if isinstance(procedure, ToolProcedure) and procedure.implementation.kind in (
        "skill_instruction",
        "registered_instruction",
    ):
        if procedure.max_model_turns != 1 or result.get("isError"):
            raise ValueError("A single successful instruction turn is required")
        return validate_values(procedure.outputs, result.get("structuredContent"))
    return structured_outputs(draft, result)


def case_key(case_id: str, repetition: int) -> str:
    return f"{case_id}:{repetition}"
