"""Read the model family agreed for a specific ordinary review attempt.

Do not inspect current preferences, discover a provider or rerun authorization.
A route is one half of the evidence. The caller must still verify the supplier
receipt and debit for every participant used in the comparison.
"""

from dataclasses import dataclass

from app.application.workbench.formal_orchestration_execution import (
    check_isolation,
    instruction_phase,
    isolation_sources,
    producer_isolation,
)
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_execution import (
    host_snapshot,
)
from app.domain.workbench.formal_method_generated import ReviewPhaseStep
from app.domain.workbench.formal_method_plan_generated import review_group
from app.domain.workbench.formal_recursive import PlanIndex
from app.domain.workbench.ordinary_expert import ORDINARY_SOURCE, ConsumerPlan


@dataclass(frozen=True)
class ReviewRoute:
    family: str | None
    producer_family: str | None
    compare: tuple[str, ...]
    predecessors: tuple[str, ...]


def review_route(task: dict, attempt: dict) -> ReviewRoute | None:
    """Use the frozen slot and accepted revision, including approved rework."""
    refs = attempt.get("refs") or {}
    if (
        task.get("pack_source") != ORDINARY_SOURCE
        or refs.get("kind") != "formal_orchestration_step"
    ):
        return None
    try:
        snapshot = host_snapshot(task)
        if not isinstance(snapshot, ConsumerPlan):
            return None
        edge = review_group(snapshot.draft.definition.procedure)
        index = refs["step_index"]
        if not edge or type(index) is not int or index < 0:
            return None
        graph = PlanIndex(snapshot)
        step = graph.leaves[index].step
        slot = graph.slot(index)
        role = step.role if isinstance(step, ReviewPhaseStep) else slot
        member = role if role in (edge.reviewer, *edge.producers[1:]) else None
        quote = refs["instruction_quote"]
        if (
            refs.get("snapshot_digest") != task["pack_digest"]
            or quote.get("snapshot_digest") != task["pack_digest"]
            or quote.get("caller") != ORDINARY_SOURCE
            or refs.get("slot") != slot
            or attempt["step_id"] != slot
            or attempt["step_version"] != digest(graph.step_identity(task, index))
            or refs.get("review_member") != member
            or refs.get("review_phase") != instruction_phase(snapshot, step, slot)
        ):
            return None
        if not snapshot.matches_route(slot, step, quote):
            return None
        required: tuple[str, ...] = ()
        if role == edge.reviewer and edge.requirement == "different_model_family":
            required = (
                (step.producer,)
                if isinstance(step, ReviewPhaseStep)
                else edge.different_family_from
            )
        return ReviewRoute(
            quote.get("family"),
            quote.get("producer_family"),
            required,
            isolation_sources(edge, (node.step for node in graph.leaves[:index])),
        )
    except (
        WorkbenchError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        StopIteration,
    ):
        return None


def isolated(attempts: list[dict], attempt: dict, route: ReviewRoute) -> bool:
    try:
        own = producer_isolation(attempts, attempt["step_id"])
        check_isolation(attempts, route.predecessors, attempt["refs"])
        return own["attempt_id"] == str(attempt["id"])
    except (WorkbenchError, ValueError, KeyError, TypeError, AttributeError):
        return False
