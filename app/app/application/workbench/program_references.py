"""The same immutable pin is checked before opening either side of a binding."""

from typing import Literal

from app.application.ports.program_choices import ProgramChoices
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.method_capabilities import ProgramPin
from app.domain.workbench.program_controls import ProgramControlRecord, ProgramTarget
from app.domain.workbench.program_references import ProgramReference, ProgramReferences
from app.domain.workbench.registry_sources import RegisteredSource


def program_pin(row: ProgramControlRecord, target: ProgramTarget) -> ProgramPin:
    if not row.program_contract:
        raise NotFound("Program contract not found")
    return RegisteredSource.model_validate(
        {
            **target.model_dump(),
            "kind": "script",
            "name": row.name,
            "program_contract": row.program_contract,
        }
    ).program_pin()


async def check_owner(repo: ProgramChoices, owner: str, target: ProgramTarget) -> None:
    async with repo.transaction():
        await repo.program_control(owner, target)


async def references(
    repo: ProgramChoices, owner: str, pin: ProgramPin
) -> tuple[list[ProgramReference], tuple[Literal["chat", "work"], ...], str]:
    latest = await repo.program_defaults(owner)
    kinds: tuple[Literal["chat", "work"], ...] = ("chat", "work")
    expected = pin.model_dump(mode="json")
    selected: list[Literal["chat", "work"]] = []
    if latest:
        choices = latest.choices.model_dump(mode="json")
        for kind in kinds:
            if any(
                all(choice.get(key) == value for key, value in expected.items())
                for choice in choices[kind]
            ):
                selected.append(kind)
    presets = tuple(selected)
    settings = await repo.discovery_settings(owner)
    rows = await repo.program_references(owner, pin)
    defaults = tuple(kind for kind in ("chat", "work") if getattr(settings, kind))
    items = [
        ProgramReference.model_validate(
            {
                **r.model_dump(exclude={"current_skill"}),
                "defaults": defaults if r.current_skill else (),
            }
        )
        for r in rows
    ]
    stamp = digest(
        [
            str(owner),
            expected,
            presets,
            [r.model_dump(mode="json") for r in items],
        ]
    )
    return items, presets, stamp


async def related(
    repo: ProgramChoices,
    owner: str,
    target: ProgramTarget,
    page: int,
    revision: str | None,
) -> ProgramReferences:
    async with repo.transaction():
        row = await repo.program_control(owner, target)
        items, presets, stamp = await references(repo, owner, program_pin(row, target))
        start = (page - 1) * 12
        if (start and (not revision or start >= len(items))) or (
            revision and revision != stamp
        ):
            raise StaleStateVersion("Review program references from the first page")
        return ProgramReferences(
            **target.model_dump(),
            items=items[start : start + 12],
            presets=presets,
            total=len(items),
            page=page,
            revision=stamp,
        )
