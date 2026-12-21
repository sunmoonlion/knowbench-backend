"""Project the same pinned version into a search result, default or session choice."""

from app.domain.workbench.conversation_programs import (
    ConversationVersion,
    ProgramSummary,
)
from app.domain.workbench.registry_sources import RegisteredSource


def summary(row, *, expected: ConversationVersion | None = None) -> ProgramSummary:
    source = RegisteredSource(
        kind="script",
        source_id=row.source_id,
        version=row.version,
        name=row.name,
        digest=row.digest,
        program_contract=row.program_contract,
    )
    contract = source.program_contract
    if contract is None:
        raise ValueError("No program interface for this version")
    entries = contract.entries()
    key = expected.entry_key if expected else None
    valid = key in entries if contract.alternatives else key is None
    current = ConversationVersion(
        **source.program_pin().model_dump(),
        control_revision=row.control_revision,
        entry_key=key,
    )
    status = row.state
    if status in {"deleting", "deleted"}:
        status = "deleted"
    elif not row.verified or (
        status == "active" and contract.caller_limit == "runtime"
    ):
        status = "unavailable"
    elif (
        status == "active"
        and expected is not None
        and (not valid or current != expected)
    ):
        status = "changed"
    return ProgramSummary(
        pin=expected or current,
        name=source.name,
        purpose=contract.purpose,
        entry=entries[key].kind if key in entries else contract.entrypoint.kind,
        entries=tuple(entries) if contract.alternatives else (),
        status=status,
    )


def index(rows):
    return {(row.source_id, row.version): row for row in rows if row.program_contract}
