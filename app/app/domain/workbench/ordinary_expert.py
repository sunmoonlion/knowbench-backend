"""The consumer's confirmed fixed plan, pinned to an ordinary match and local sources."""

from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, PrivateAttr, model_validator

from app.domain.workbench.capabilities import digest
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodDraft,
    FormalMethodSource,
)
from app.domain.workbench.formal_method_generated import (
    Digest,
    MethodRef,
    Orchestration,
    ReviewPhaseStep,
    Strict,
    ToolProcedure,
)
from app.domain.workbench.review_routes import ModelConnection

ORDINARY_SOURCE = "formal-expert"
CONFIRMED = "task/formal_expert_execution_confirmed"


class MaterialPin(Strict):
    material_id: UUID
    version_no: int = Field(strict=True, gt=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ConsumerMethod(Strict):
    reference: MethodRef
    draft: FormalMethodDraft


class BusinessAction(Strict):
    """An offer identifies one execution path, even for repeated permissions."""

    action_id: Digest
    scope_id: Digest
    operation: str
    effect: str
    reason: Literal["eligible", "per_action", "platform", "unresolved"]
    approved: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def eligible_only(self):
        if self.approved and self.reason != "eligible":
            raise ValueError("Only an eligible operation may be approved early")
        return self


def decision_ref(task, action):
    return digest(
        [
            str(task["owner_actor_id"]),
            str(task["id"]),
            task["pack_digest"],
            action.action_id,
        ]
    )


class ExecutionScope(Strict):
    """The owner's limit on one required path. Relative limits start at confirmation."""

    scope_id: Digest
    until: AwareDatetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    minutes: int | None = Field(
        default=None, strict=True, gt=0, le=1440, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def single_limit(self):
        if self.until is not None and self.minutes is not None:
            raise ValueError("Choose one time limit per path")
        return self

    def deadline(self, start: datetime) -> datetime:
        from app.domain.workbench.method_authorization import METHOD_SCOPE_HOURS

        cap = start + timedelta(hours=METHOD_SCOPE_HOURS)
        if self.minutes is not None:
            return min(cap, start + timedelta(minutes=self.minutes))
        return min(cap, self.until) if self.until is not None else cap


class TaskModel(ModelConnection):
    connection_name: str = Field(min_length=1)
    revision: int = Field(strict=True, gt=0)
    role_version: str = Field(min_length=1)
    source: Literal["default", "personal", "task"]


class ConsumerPlan(Strict):
    approved_increase: Digest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    task_models: dict[Literal["executor", "reviewer"], TaskModel] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )

    runtime_contract: Literal["knowbench/formal-expert/v1"] = (
        "knowbench/formal-expert/v1"
    )
    temporary: bool = Field(default=False, exclude_if=lambda value: not value)
    match_task_id: UUID
    preparation_revision: int = Field(gt=0)
    preview_digest: Digest
    reference: MethodRef
    draft: FormalMethodDraft
    arguments: dict[str, Any]
    dependencies: tuple[ConsumerMethod, ...]
    materials: dict[str, MaterialPin] = Field(
        default_factory=dict, exclude_if=lambda pins: not pins
    )
    slot_sources: dict[str, FormalMethodSource] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    resources: dict[str, ExecutionScope]
    business_actions: dict[str, BusinessAction]
    scope_hours: int | None = Field(
        default=None, strict=True, gt=0, exclude_if=lambda value: value is None
    )
    _review_rounds: tuple[dict, ...] = PrivateAttr(default=())
    policies: dict[str, str]
    caller: Literal["host"] = "host"

    @model_validator(mode="after")
    def verify_plan(self):
        if (
            self.approved_increase is not None
            and self.approved_increase != self.preview_digest
        ):
            raise ValueError("Wrong approval for this budget change")
        from app.domain.workbench.formal_execution import (
            expanded_plan,
            invocation_definition,
            plan_slot,
        )
        from app.domain.workbench.formal_method_plan_generated import (
            validate_plan_inputs,
            verify_plan_source_policies,
        )

        if (
            not isinstance(self.draft.definition.procedure, Orchestration)
            or self.draft.definition.digest() != self.reference.digest
        ):
            raise ValueError("Consumer root digest changed")
        graph = expanded_plan(self)
        if (
            self.draft.allowed_callers != ("host",)
            or any(
                method.reference not in graph.dependencies
                for method in self.dependencies
            )
            or len(graph.dependencies) != len(self.dependencies)
            or any(
                m.draft.allowed_callers != ("host",)
                or (
                    isinstance(m.draft.definition.procedure, Orchestration)
                    and m.draft.definition.procedure.collaboration
                )
                or (
                    m.draft.source is not None
                    and (
                        m.draft.source.kind
                        not in (
                            "mcp",
                            "a2a",
                            "service_function",
                            "skill_script",
                            "registered_script",
                            "skill_instruction",
                            "registered_instruction",
                        )
                        or m.draft.source.license_basis == "pending"
                    )
                )
                for m in self.dependencies
            )
            or (self.scope_hours is not None) != (graph.depth > 2)
            or set(self.policies)
            != {plan_slot(n.path, nested=graph.depth > 2) for n in graph.leaf_nodes}
        ):
            raise ValueError("Unsupported ordinary execution snapshot")
        if self.business_actions.keys() != self.policies.keys() or len(
            {a.action_id for a in self.business_actions.values()}
        ) != len(self.business_actions):
            raise ValueError("Expected one decision for each confirmed operation")
        if self.resources.keys() != self.policies.keys() or len(
            {s.scope_id for s in self.resources.values()}
        ) != len(self.resources):
            raise ValueError("Expected a distinct resource decision for each step")
        reads = set()
        for leaf in graph.leaf_nodes:
            procedure = leaf.definition.procedure
            if not isinstance(procedure, ToolProcedure):
                raise ValueError("Expected a fixed tool step")
            impl = procedure.implementation
            if impl.kind != "service_function":
                continue
            if (impl.source, impl.entry) != ("knowbase", "read_method_input"):
                raise ValueError("Unsupported ordinary service function")
            reads.add(plan_slot(leaf.path, nested=graph.depth > 2))
        if self.materials.keys() != reads:
            raise ValueError("Material selections must match the frozen read steps")
        validate_plan_inputs(invocation_definition(self), self.arguments)
        verify_plan_source_policies(
            invocation_definition(self), graph, reject_root_constrained_inputs=True
        )
        return self

    @property
    def method_id(self):
        return self.reference.method_id

    @property
    def version(self):
        return str(self.reference.version)

    @property
    def definition_digest(self):
        return self.reference.digest

    def matches_route(self, slot: str, step, quote: dict) -> bool:
        """Both dispatch and later receipt checks use the same approved policy."""
        expected = self.policies.get(slot)
        if isinstance(step, ReviewPhaseStep) and step.iteration:
            expected = self._review_rounds[step.iteration - 1]["policies"].get(
                step.template
            )
        basis = {
            k: v for k, v in quote.items() if k not in ("snapshot_digest", "caller")
        }
        return digest(basis) == expected

    def execution_source(self, method, slot: str | None = None):
        if slot and slot in self.slot_sources:
            return self.slot_sources[slot]
        return method.draft.source

    def identity(self):
        return {
            "match_task_id": str(self.match_task_id),
            "preparation_revision": self.preparation_revision,
            "preview_digest": self.preview_digest,
        }

    def task_columns(self):
        document = self.model_dump(mode="json", by_alias=True)
        return {
            "pack_source": ORDINARY_SOURCE,
            "pack_digest": digest(document),
            "pack_snapshot": document,
        }
