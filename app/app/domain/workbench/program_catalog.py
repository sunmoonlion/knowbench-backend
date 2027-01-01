"""Project the same pinned version into a search result, default or session choice."""

from collections.abc import Iterable
from uuid import UUID

from app.domain.workbench.conversation_programs import (
    ConversationVersion,
    ProgramSummary,
)
from app.domain.workbench.program_controls import State
from app.domain.workbench.registry_sources import RegisteredSource


class CatalogEntry(RegisteredSource):
    control_revision: int
    state: State
    verified: bool | None


def summary(
    row: CatalogEntry,
    *,
    expected: ConversationVersion | None = None,
    matched: set[str] | None = None,
    suggested: bool = False,
) -> ProgramSummary:
    contract = row.program_contract
    if contract is None:
        raise ValueError("No program interface for this version")
    entries = contract.entries()
    if matched is not None:
        entries = {k: v for k, v in entries.items() if k in matched}
        if not entries:
            raise ValueError("No matching entry in this version")
    key = expected.entry_key if expected else None
    valid = key in entries if contract.alternatives else key is None
    current = ConversationVersion(
        **row.program_pin().model_dump(),
        control_revision=row.control_revision,
        entry_key=key,
    )
    if row.state == "deleting" or row.state == "deleted":
        status = "deleted"
    elif not row.verified or (
        row.state == "active" and contract.caller_limit == "runtime"
    ):
        status = "unavailable"
    elif (
        row.state == "active"
        and expected is not None
        and (not valid or current != expected)
    ):
        status = "changed"
    else:
        status = row.state
    return ProgramSummary(
        pin=expected or current,
        suggested=suggested,
        name=row.name,
        purpose=contract.purpose,
        entry=entries[key].kind
        if key in entries
        else next(iter(entries.values())).kind,
        entries=tuple(entries) if contract.alternatives else (),
        status=status,
    )


def index(rows: Iterable[CatalogEntry]) -> dict[tuple[UUID, int], CatalogEntry]:
    return {(row.source_id, row.version): row for row in rows}
