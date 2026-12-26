"""One conversation turn uses the exact account already mounted on its sandbox."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypedDict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.ai_roles import (
    DEFAULT_MODEL,
    INTERACTOR,
    Role,
    RoleUnavailable,
)
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.review_routes import Identifier, ModelConnection
from app.domain.workbench.turn_budget import TurnBudget, TurnScene

if TYPE_CHECKING:
    from app.application.workbench.default_agent import Assignment


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    credential_id: UUID
    model: Identifier


class TurnChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    basis: str = Field(pattern=r"^[a-f0-9]{64}$")
    selected: Selection | None
    platform_budget: TurnBudget


class ChangedChoice(StaleStateVersion):
    code = "model_selection_changed"


class TurnPreview(TypedDict):
    budget_scene: TurnScene
    basis: str
    role: str
    role_version: str
    options: list[dict[str, Any]]
    inherited: dict[str, Any] | None
    source: Literal["personal", "default"]


@dataclass(frozen=True)
class TurnModels:
    basis: str
    options: list[dict[str, Any]]
    inherited: dict[str, Any] | None
    personal: bool

    def summary(self, scene: TurnScene) -> TurnPreview:
        return TurnPreview(
            budget_scene=scene,
            basis=self.basis,
            role=INTERACTOR.id,
            role_version=INTERACTOR.version,
            options=self.options,
            inherited=self.inherited,
            source="personal" if self.personal else "default",
        )

    def resolve(self, choice: TurnChoice) -> tuple[ModelConnection | None, int | None]:
        if choice.basis != self.basis:
            raise ChangedChoice("Review this turn's model and recipient again")
        selected = choice.selected
        option = (
            self.inherited
            if not selected
            else next(
                (
                    o
                    for o in self.options
                    if o["credential_id"] == str(selected.credential_id)
                    and o["model"] == selected.model
                ),
                None,
            )
        )
        if option is None:
            raise RoleUnavailable()
        if not option["credential_id"]:
            return None, None
        return ModelConnection(
            credential_id=UUID(option["credential_id"]),
            model=option["model"],
            provider=option["provider"],
        ), option["revision"]


def usable_on_sandbox(row: dict[str, Any], sandbox: dict[str, Any]) -> bool:
    return (
        row["status"] == "active"
        and str(row["id"]) == str(sandbox.get("model_credential_id"))
        and (row["sandbox_id"] is None or str(row["sandbox_id"]) == str(sandbox["id"]))
    )


def _option(row: dict[str, Any] | None, name: str | None) -> dict[str, Any]:
    if row is None:
        return dict(
            **DEFAULT_MODEL.model_dump(),
            credential_id=None,
            connection_id=None,
            revision=None,
            connection_name=None,
            destination=None,
        )
    return dict(
        credential_id=str(row["id"]),
        provider=row["provider"],
        model=name,
        connection_id=str(row["connection_id"]),
        revision=row["revision"],
        connection_name=row["connection_name"] or row["provider"],
        destination=row["base_url"],
    )


async def turn_models(
    repo: WorkbenchStore,
    owner: str,
    sandbox: dict[str, Any],
    *,
    kind: str,
    project_id: str | UUID | None = None,
    session: dict[str, Any] | None = None,
    role: Role = INTERACTOR,
) -> TurnModels:
    prefs = await repo.get_prefs(owner)
    preference = prefs["role_bindings"].get(role.id)
    account = sandbox.get("model_credential_id")
    options = []
    inherited = None
    if account:
        for row in await repo.list_credentials(owner):
            if not usable_on_sandbox(row, sandbox):
                continue
            for name in row["model_names"]:
                option = _option(row, name)
                options.append(option)
                if preference == {
                    k: option[k] for k in ("credential_id", "provider", "model")
                } or (
                    not preference
                    and name == DEFAULT_MODEL.model
                    and row["provider"] == DEFAULT_MODEL.provider
                ):
                    inherited = option
    elif not sandbox.get("provisioned") and not preference:
        # An operator registration without an account can only use the platform default.
        inherited = _option(None, DEFAULT_MODEL.model)
    scope = [
        owner,
        role.id,
        role.version,
        kind,
        str(project_id) if project_id else None,
        [str(session["id"]), session["state_version"]] if session else None,
        str(sandbox["id"]),
        str(sandbox.get("provision_revision")),
        str(account),
        prefs["revision"],
        preference,
        options,
        inherited,
    ]
    return TurnModels(
        digest(scope),
        options,
        inherited,
        bool(preference),
    )


def mount_identity(sandbox: dict[str, Any]) -> tuple[object, ...]:
    # A status refresh alone can change the provision revision. The live
    # channel belongs to its actual endpoint, capability and mounted account.
    return tuple(
        sandbox.get(field)
        for field in (
            "id",
            "owner_actor_id",
            "app_server_url",
            "token_ref",
            "codex_version",
            "model_credential_id",
        )
    )


class RouteWithheld(RoleUnavailable):
    """Only raised by the local account gate before a native turn is issued."""


async def require_turn_route(
    repo: WorkbenchStore,
    session: dict[str, Any],
    assignment: Assignment,
    *,
    linked: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the original choice again at the dispatch boundary."""
    if (
        assignment.platform_budget
        and assignment.platform_budget.scene != session["kind"]
    ):
        raise RouteWithheld()
    owner = str(session["owner_actor_id"])
    sandbox = await repo.get_sandbox(
        str(session["sandbox_id"]), owner_actor_id=owner, for_update=linked is not None
    )
    mounted = sandbox.get("model_credential_id")
    if linked is not None and mount_identity(linked) != mount_identity(sandbox):
        raise RouteWithheld()
    if assignment.model_basis and bool(assignment.model_connection) != bool(mounted):
        raise RouteWithheld()
    pin, route = assignment.model_connection, assignment.planned_model
    if not route or (pin is None and route != DEFAULT_MODEL):
        raise RouteWithheld()
    if pin and (
        str(pin.credential_id) != str(mounted)
        or (pin.provider, pin.model) != (route.provider, route.model)
    ):
        raise RouteWithheld()
    if not mounted:
        if sandbox.get("provisioned"):
            raise RouteWithheld()
        return sandbox, _option(None, route.model)
    if linked is not None and not await repo.lock_active_credential(
        owner, str(mounted)
    ):
        raise RouteWithheld()
    for c in await repo.list_credentials(owner):
        if (
            usable_on_sandbox(c, sandbox)
            and c["provider"] == route.provider
            and route.model in c["model_names"]
            and (
                assignment.credential_revision is None
                or c["revision"] == assignment.credential_revision
            )
        ):
            return sandbox, _option(c, route.model)
    raise RouteWithheld()
