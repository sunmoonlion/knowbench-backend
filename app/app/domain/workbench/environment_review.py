"""The sole program executor today is the isolated cloud Python runner."""

from datetime import UTC, datetime
from uuid import UUID

from app.domain.security import Principal
from app.domain.workbench.script_contract_generated import program_baseline

REVIEWER = "knowbench.environment"
MANAGER = "knowbench.manager"
BASELINE = program_baseline()
CLOUD_SCOPE = "cloud"


def staff_id(staff: Principal, *roles: str) -> UUID | None:
    if (
        staff.app != "knowbench"
        or staff.surface != "admin"
        or staff.actor_type != "user"
        or staff.expires_at <= datetime.now(UTC)
        or len(staff.roles) != 1
        or staff.roles[0] not in roles
    ):
        return None
    return staff.actor_id


def reviewer_id(staff: Principal) -> UUID | None:
    return staff_id(staff, REVIEWER, MANAGER)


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
    if state == "verification":
        return ["verify", "transfer"]
    if state == "preparing":
        return ["transfer"]
    return []
