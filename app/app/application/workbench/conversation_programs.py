"""An owner's program choices belong to one conversation or future conversations."""

from collections.abc import Mapping, Sequence
from uuid import UUID

from app.application.classification_replica import Replica
from app.application.ports.program_choices import ProgramChoices
from app.application.workbench.resource_catalog import resource_plan
from app.domain.workbench.conversation_programs import (
    ConversationVersion,
    ProgramDefaultReceipt,
    ProgramDefaults,
    ProgramPick,
    ProgramSearch,
    ProgramSummary,
    ReviewedDefaults,
    ReviewedPick,
    SaveProgramDefaults,
)
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_catalog import index, summary
from app.domain.workbench.resource_catalog import ResourceQuery


async def search(
    repo: ProgramChoices, owner: str, query: ResourceQuery, client: Replica | None
) -> ProgramSearch:
    rows = await repo.search_programs(
        owner, query, await resource_plan(query.classification, client)
    )
    return ProgramSearch(items=tuple(rows[:12]), more=len(rows) > 12)


async def _review(
    repo: ProgramChoices,
    owner: str,
    pins: Sequence[ConversationVersion],
    *,
    saving: bool = False,
) -> tuple[ProgramSummary, ...]:
    if not pins:
        return ()
    records = index(await repo.chosen_programs(owner, pins, lock=saving))
    result = []
    for pin in pins:
        row = records.get((pin.source_id, pin.version))
        if row is None or row.digest != pin.digest:
            raise NotFound("No such personal program")
        item = summary(row, expected=pin)
        if saving and item.status != "active":
            raise StaleStateVersion(
                "Check the selected program version and access again"
            )
        result.append(item)
    return tuple(result)


async def review_selection(
    repo: ProgramChoices,
    owner: str,
    raw: Sequence[ProgramPick | Mapping[str, object]],
    *,
    saving: bool = False,
) -> list[ReviewedPick]:
    picks = [ProgramPick.model_validate(item) for item in raw]
    checked = await _review(repo, owner, [item.pin() for item in picks], saving=saving)
    return [
        ReviewedPick(**item.model_dump(), scope=pick.scope)
        for item, pick in zip(checked, picks, strict=True)
    ]


async def defaults(repo: ProgramChoices, owner: str) -> ReviewedDefaults:
    row = await repo.program_defaults(owner)
    if not row:
        return ReviewedDefaults(revision=0, chat=(), work=())
    choices = row.choices
    checked = await _review(repo, owner, choices.chat + choices.work)
    n = len(choices.chat)
    return ReviewedDefaults(revision=row.revision, chat=checked[:n], work=checked[n:])


async def receipt(repo: ProgramChoices, owner: str, op: UUID) -> ProgramDefaultReceipt:
    row = await repo.default_program_receipt(owner, op)
    if row is None:
        raise NotFound("No default decision for this operation")
    return row


async def save(
    repo: ProgramChoices, owner: str, cmd: SaveProgramDefaults
) -> ProgramDefaultReceipt:
    choices = ProgramDefaults(chat=cmd.chat, work=cmd.work)
    async with repo.transaction():
        previous = await repo.default_program_receipt(
            owner, cmd.operation_id, for_change=True
        )
        if previous is not None:
            if previous.choices != choices or previous.revision != cmd.revision + 1:
                raise IdempotencyConflict(
                    "This operation saved different program defaults"
                )
            return previous
        current = await repo.program_defaults(owner)
        if cmd.revision != (current.revision if current else 0):
            raise StaleStateVersion("Check the latest chat and work defaults")
        await _review(repo, owner, choices.chat + choices.work, saving=True)
        return await repo.record_program_defaults(owner, cmd, choices)
