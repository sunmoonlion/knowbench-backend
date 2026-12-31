"""Trusted AI duties. A model binding grants neither access nor execution rights."""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from app.domain.organization_delivery import ORGANIZE
from app.domain.workbench.bounded_turn import (
    MCP_WORDING,
    PROGRAM_ASSISTANCE,
    SERVICE_ANSWER,
    SKILL_SUGGESTIONS,
)
from app.domain.workbench.errors import RuntimeCapabilityGap
from app.domain.workbench.review_routes import RouteKey


@dataclass(frozen=True)
class Role:
    id: str
    instruction: str
    version: str = "1"
    access: Literal["read", "session", "step"] = "read"


# An execution must declare a duty or explicitly opt out. A container
# delegates this choice to its steps and cannot itself start a model call.
NO_AI: Literal["not_required"] = "not_required"
ExecutionDuty = Role | Literal["not_required"]


# The application supplies task-specific instructions and enforces its own
# input and output contract. There is no global registry of business actions.
INTERACTOR = Role(
    "interactor",
    "Clarify the request and explain the available evidence. Use only authorized session resources. Distinguish answers from actions actually taken. Never infer consent to new work.",
    access="session",
)
PLANNER = Role(
    "planner",
    "Propose a feasible approach using only eligible inputs and resources. Identify dependencies, unmet requirements and questions. Do not execute or adopt the proposal.",
)
EXECUTOR = Role(
    "executor",
    "Complete only the assigned task with authorized inputs and operations. Return only the requested output and evidence. A draft is a candidate. Do not adopt, execute or publish it without a separate authorized action.",
    access="step",
)
REVIEWER = Role(
    "reviewer",
    "Check only the evidence released for this stage against the supplied criteria. Report findings, discrepancies and uncertainties. Do not change the submission, approve it or sign for the user.",
)
SYNTHESIZER = Role(
    "synthesizer",
    "Combine released results, attribute sources and preserve disagreements, omissions and incompatible assumptions. Do not invent contributions, alter originals or declare a winner.",
)
COORDINATOR = Role(
    "coordinator",
    "Propose the division of work, handoffs and isolation requirements among eligible participants. Report gaps. Do not dispatch, contact others, authorize access or allocate funds.",
)
ROLES = MappingProxyType(
    {
        role.id: role
        for role in (INTERACTOR, PLANNER, EXECUTOR, REVIEWER, SYNTHESIZER, COORDINATOR)
    }
)

# The launch default. Per-user choices live in preferences as exact connection references.
DEFAULT_MODEL = RouteKey(provider="kimi", model="kimi-k3")


class RoleUnavailable(RuntimeCapabilityGap):
    code = "ai_role_unavailable"

    def __init__(self):
        super().__init__("本次操作的 AI 职责、版本或模型不可用，已停止派工。")


def resolve_role(role_id: str, version: str) -> Role:
    role = ROLES.get(role_id)
    if not role or role.version != version:
        raise RoleUnavailable()
    return role


def role_models() -> list[dict[str, str]]:
    """Safe settings projection, without instructions, endpoints or credentials."""
    return [
        {
            "ai_role": role.id,
            "role_version": role.version,
            **DEFAULT_MODEL.model_dump(),
        }
        for role in ROLES.values()
    ]


def instruction_role(phase: str | None, *, purpose: str | None = None) -> Role:
    if purpose in (MCP_WORDING, PROGRAM_ASSISTANCE, SKILL_SUGGESTIONS, ORGANIZE):
        if phase is not None:
            raise RoleUnavailable()
        return EXECUTOR
    if purpose == SERVICE_ANSWER:
        if phase is not None:
            raise RoleUnavailable()
        return INTERACTOR
    if phase in ("blind", "comparison", "review"):
        return REVIEWER
    if phase in (None, "revision"):
        return EXECUTOR
    raise RoleUnavailable()
