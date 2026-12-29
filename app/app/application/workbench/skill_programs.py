"""Use the center's own program catalog. Never register, authorize or run on import."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.skill_programs import SkillPrograms


async def programs_for(
    repo: WorkbenchStore, owner: str, assets: Iterable[dict[str, Any]]
) -> SkillPrograms:
    ids = {
        requirement["source_id"]
        for asset in assets
        if asset["kind"] == "skill"
        for requirement in asset["detail"].get("program_requirements", [])
    }
    return SkillPrograms(
        await repo.direct_registrations(owner, source_ids=sorted(ids)) if ids else ()
    )


async def verify_choices(
    repo: WorkbenchStore, owner: str, fields: dict[str, Any]
) -> None:
    """Declarations may be unresolved. Additional choices must still be available."""
    # Lock matching declarations too so a concurrent stop sees the new reference.
    choices = fields.get("program_requirements", [])
    checked = {}
    for item in sorted(choices, key=lambda r: (r["source_id"], r["version"])):
        try:
            pin = (item["source_id"], item["version"], item["digest"])
            if pin not in checked:
                checked[pin] = await repo.source_metadata(owner, *pin)
            row = checked[pin]
            if (
                row.program_contract
                and row.program_pin().contract_digest == item["contract_digest"]
                and item["entry"] in row.program_contract.entries()
            ):
                continue
        except (NotFound, CapabilityError):
            pass
        if item["origin"] == "confirmed":
            raise StaleStateVersion("Review the selected program version and interface")
