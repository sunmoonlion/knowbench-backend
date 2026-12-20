"""Versioned program dependencies. Matching is scoped to the owner's visible programs."""

from typing import Annotated, Literal

from pydantic import AfterValidator, Field, field_validator

from app.domain.workbench.method_capabilities import ProgramPin
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.skill_suggestions import SuggestionEvidence


class ProgramRequirement(ProgramPin):
    purpose: str = Field(min_length=1, max_length=300)

    @field_validator("purpose")
    @classmethod
    def usage(cls, value: str) -> str:
        if value != value.strip() or not value.isprintable():
            raise ValueError("Describe when the program is needed")
        return value


def _unique(items: list[ProgramRequirement]):
    if len({(i.source_id, i.version) for i in items}) != len(items):
        raise ValueError("Describe each program version once")
    return items


ProgramRequirements = Annotated[
    list[ProgramRequirement], Field(max_length=30), AfterValidator(_unique)
]


class EditionProgram(ProgramRequirement):
    origin: Literal["declared", "confirmed"]
    suggestion: SuggestionEvidence | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class ProgramOption(ProgramPin):
    name: str
    entry: str
    purpose: str


class ProgramMatch(ProgramPin):
    status: Literal["matched", "unavailable", "different"]
    name: str | None = None


class SkillPrograms:
    def __init__(self, sources=()):
        self._options = {}
        for source in sources:
            row = RegisteredSource.model_validate(source)
            contract = row.program_contract
            if contract is not None:
                self._options[row.source_id, row.version] = ProgramOption(
                    **row.program_pin().model_dump(),
                    name=row.name,
                    entry=contract.entrypoint.path,
                    purpose=contract.purpose,
                )

    def options(self):
        return list(self._options.values())

    def matches(self, detail):
        result = []
        for entry in detail.get("program_requirements", []):
            pin = ProgramPin.model_validate(
                {k: entry[k] for k in ProgramPin.model_fields}
            )
            option = self._options.get((pin.source_id, pin.version))
            exact = (
                option
                and option.digest == pin.digest
                and option.contract_digest == pin.contract_digest
            )
            result.append(
                ProgramMatch(
                    **pin.model_dump(),
                    name=option.name if option and exact else None,
                    status="matched"
                    if exact
                    else "different"
                    if option
                    else "unavailable",
                ).model_dump(mode="json")
            )
        return result
