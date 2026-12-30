"""One execution context for a single work item. Never shared across requests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.application.ports.workbench import AppServerConnection
from app.application.workbench.engine import turns
from app.domain.workbench.ai_roles import (
    DEFAULT_MODEL,
    REVIEWER,
    Role,
    RoleUnavailable,
    instruction_role,
    resolve_role,
)
from app.domain.workbench.bounded_turn import same_turn
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.collaboration_rules import CollaborationRules
from app.domain.workbench.review_routes import ModelConnection, RouteKey
from app.domain.workbench.turn_budget import TurnBudget


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    definition_id: str = Field(min_length=1)
    definition_version: str = Field(min_length=1)
    work_id: str = Field(min_length=1)
    participant_id: str | None = None
    agent_id: str | None = None  # reserved for a verified long-lived identity
    collaboration: CollaborationRules | None = None  # absent on historical work
    human_role: Literal["session_owner", "not_required"] | None = None
    ai_role: str | None = None
    role_version: str | None = None
    role_phase: str | None = None
    model_connection: ModelConnection | None = None
    planned_model: RouteKey | None = None

    model_source: Literal["default", "personal", "turn", "task"] | None = None
    credential_revision: int | None = Field(default=None, ge=1)
    sandbox_revision: str | None = None
    platform_budget: TurnBudget | None = None
    model_basis: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    def bind_turn(
        self,
        connection: ModelConnection | None,
        *,
        source: Literal["default", "personal", "turn", "task"],
        revision: int | None,
        basis: str,
        sandbox_revision: str,
        platform_budget: TurnBudget | None = None,
    ) -> Assignment:
        route = (
            RouteKey(provider=connection.provider, model=connection.model)
            if connection
            else DEFAULT_MODEL
        )
        return self.model_copy(
            update={
                "model_connection": connection,
                "planned_model": route,
                "model_source": source,
                "credential_revision": revision,
                "model_basis": basis,
                "platform_budget": platform_budget,
                "sandbox_revision": sandbox_revision,
            }
        )

    def result_recipient(self) -> str:
        """The interaction role and destination persist. Work and participant IDs rotate."""
        return digest(
            self.model_dump(
                mode="json",
                include={
                    "definition_id",
                    "definition_version",
                    "collaboration",
                    "agent_id",
                    "human_role",
                    "ai_role",
                    "role_version",
                    "role_phase",
                    "planned_model",
                    "model_connection",
                    "credential_revision",
                    "sandbox_revision",
                    "platform_budget",
                },
            )
        )

    def bind_instruction(self, quote: dict) -> Assignment:
        role = self.require_role()
        if (
            not isinstance(quote, dict)
            or quote.get("role_version") != role.version
            or quote.get("model_source") not in ("default", "personal", "task")
            or type(quote.get("credential_revision")) is not int
            or quote["credential_revision"] < 1
            or not {"provider", "model", "credential_id"} <= quote.keys()
        ):
            raise RoleUnavailable()
        pin = ModelConnection.model_validate(
            {key: quote[key] for key in ("provider", "model", "credential_id")}
        )
        return self.model_copy(
            update={
                "model_connection": pin,
                "planned_model": RouteKey(provider=pin.provider, model=pin.model),
                "model_source": quote["model_source"],
                "credential_revision": quote["credential_revision"],
                "model_basis": digest(quote),
            }
        )

    def bind(self, prefs: dict) -> Assignment:
        role = self.require_role()
        pin = (
            prefs.get("reviewer")
            if role == REVIEWER
            else prefs["role_bindings"].get(role.id)
        )
        connection = ModelConnection.model_validate(pin) if pin else None
        route = DEFAULT_MODEL
        if connection:
            route = RouteKey(provider=connection.provider, model=connection.model)
        return self.model_copy(
            update={"model_connection": connection, "planned_model": route}
        )

    def require_role(self) -> Role:
        if (
            self.agent_id is not None
            or not self.human_role
            or not self.ai_role
            or not self.role_version
            or not self.participant_id
        ):
            raise RoleUnavailable()
        return resolve_role(self.ai_role, self.role_version)

    def record(self) -> dict:
        return self.model_dump(mode="json", exclude_none=True)

    def for_role(
        self,
        role: Role | None,
        *,
        human_role: Literal["session_owner", "not_required"] | None,
        phase: str | None = None,
    ) -> Assignment:
        # A host-only operation can belong to a work item without an AI turn.
        same = role is not None and role.id == self.ai_role
        return self.model_copy(
            update={
                "participant_id": self.participant_id
                or (str(uuid4()) if role else None),
                "human_role": human_role,
                "ai_role": role.id if role else None,
                "role_version": role.version if role else None,
                "role_phase": phase,
                "model_source": self.model_source if same else None,
                "credential_revision": self.credential_revision if same else None,
                "model_basis": self.model_basis if same else None,
                "platform_budget": self.platform_budget if same else None,
                "sandbox_revision": self.sandbox_revision if same else None,
                "planned_model": self.planned_model if same else None,
                "model_connection": self.model_connection if same else None,
            }
        )


def verify_instruction_duty(refs: dict, job: dict) -> None:
    phase = job["input"].get("phase")
    try:
        assigned = Assignment.model_validate(refs.get("agent_dispatch"))
        quote = refs["instruction_quote"]
        if assigned.bind_instruction(quote) != assigned:
            raise RoleUnavailable()
        if (
            assigned.require_role()
            == instruction_role(phase, purpose=job.get("purpose"))
            and same_turn(quote.get("caller"), job.get("purpose"))
            and assigned.human_role == "not_required"
            and assigned.role_phase == phase
            and assigned.planned_model is not None
            and all(
                refs["instruction_quote"].get(k) == v
                for k, v in assigned.planned_model.model_dump().items()
            )
        ):
            return
    except (KeyError, ValueError, RoleUnavailable):
        pass
    raise CapabilityError("Instruction role differs from the approved operation")


@dataclass(frozen=True)
class DefaultAgent:
    """Execute through the existing Codex connection or the task's original driver."""

    assignment: Assignment

    async def start_turn(
        self,
        client: AppServerConnection,
        thread_id: str,
        message: turns.Submission,
        associate: Callable[[str], None],
    ) -> dict | None:
        route = self.assignment.planned_model
        if (
            not message.request_id
            or route is None
            or message.access.model != route.model
        ):
            raise RoleUnavailable()
        return await turns.submit(client, thread_id, message, associate)

    async def drive(
        self, task_id: str, runtime: Callable[[str], Awaitable[str]]
    ) -> str:
        # Keep the original driver, queue, ledger and model/tool policy.
        return await runtime(task_id)
