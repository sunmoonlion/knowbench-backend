"""The sole program executor today is the isolated cloud Python runner."""

from datetime import UTC, datetime
from uuid import UUID

from app.domain.security import Principal
from app.domain.workbench.registry_sources import ProgramEnvironment, dependency_key
from app.domain.workbench.script_contract_generated import ScriptEnvironment

REVIEWER = "knowbench.environment"
MANAGER = "knowbench.manager"
BASELINE = ScriptEnvironment(runtime="python", version="3.13")
CLOUD_SCOPE = "cloud"


def reviewer_id(staff: Principal) -> UUID | None:
    if (
        staff.app != "knowbench"
        or staff.surface != "admin"
        or staff.actor_type != "user"
        or staff.expires_at <= datetime.now(UTC)
        or staff.roles not in ((REVIEWER,), (MANAGER,))
    ):
        return None
    return staff.actor_id


def actions(state: str, assigned: UUID | None, who: UUID, role: str) -> list[str]:
    if role == MANAGER:
        return (
            ["transfer"]
            if assigned and state in ("reviewing", "preparing", "verification")
            else []
        )
    if role != REVIEWER:
        return []
    if state in ("pending", "preparing", "verification") and assigned is None:
        return ["claim"]
    if assigned != who:
        return []
    if state == "reviewing":
        return ["prepare", "decline", "transfer"]
    if state in ("preparing", "verification"):
        return ["transfer"]
    return []


def canonical_requirements(environment: ProgramEnvironment) -> dict:
    """A package name is case-insensitive. Keep every requested version exact."""

    def pinned(item: str):
        return dependency_key(item) + "==" + item.partition("==")[2]

    return {
        **environment.model_dump(mode="json"),
        "dependencies": sorted(pinned(item) for item in environment.dependencies),
    }
