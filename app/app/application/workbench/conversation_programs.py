"""An owner's program choices belong to one conversation or future conversations."""

from app.domain.workbench.conversation_programs import (
    ProgramDefaultReceipt,
    ProgramDefaults,
    ProgramPick,
    ProgramSearch,
    ReviewedDefaults,
    ReviewedPick,
    SaveProgramDefaults,
)
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_catalog import index, summary


async def search(repo, owner, term, page):
    rows = await repo.search_programs(owner, term.strip(), page)
    return ProgramSearch(
        items=tuple(summary(row) for row in rows[:12]), more=len(rows) > 12
    )


async def _review(repo, owner, pins, *, saving=False):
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


async def review_selection(repo, owner, raw, *, saving=False):
    picks = [ProgramPick.model_validate(item) for item in raw]
    checked = await _review(repo, owner, [item.pin() for item in picks], saving=saving)
    return [
        ReviewedPick(**item.model_dump(), scope=pick.scope).model_dump(mode="json")
        for item, pick in zip(checked, picks, strict=True)
    ]


async def defaults(repo, owner):
    row = await repo.program_defaults(owner)
    if not row:
        return ReviewedDefaults(revision=0, chat=(), work=())
    choices = ProgramDefaults.model_validate(row.choices)
    checked = await _review(repo, owner, choices.chat + choices.work)
    n = len(choices.chat)
    return ReviewedDefaults(revision=row.revision, chat=checked[:n], work=checked[n:])


async def receipt(repo, owner, op):
    row = await repo.default_program_receipt(owner, op)
    if row is None:
        raise NotFound("No default decision for this operation")
    return ProgramDefaultReceipt.model_validate(row)


async def save(repo, owner, cmd: SaveProgramDefaults):
    choices = ProgramDefaults(chat=cmd.chat, work=cmd.work)
    async with repo.transaction():
        previous = await repo.default_program_receipt(
            owner, cmd.operation_id, for_change=True
        )
        if previous is not None:
            record = ProgramDefaultReceipt.model_validate(previous)
            if record.choices != choices or record.revision != cmd.revision + 1:
                raise IdempotencyConflict(
                    "This operation saved different program defaults"
                )
            return record
        current = await repo.program_defaults(owner)
        if cmd.revision != (current.revision if current else 0):
            raise StaleStateVersion("Check the latest chat and work defaults")
        await _review(repo, owner, choices.chat + choices.work, saving=True)
        row = await repo.record_program_defaults(owner, cmd, choices)
        return ProgramDefaultReceipt.model_validate(row)
