"""A use belongs to a Skill edition. Executable identity belongs to the program."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, Field, field_validator, model_validator

from app.domain.workbench.capabilities import Strict
from app.domain.workbench.method_capabilities import ProgramPin, ProgramSelection
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.skill_suggestions import Hash, SuggestionEvidence

type UsageLabel = Annotated[str, Field(min_length=1, max_length=300)]


class ProgramUsage(Strict):
    skill_id: UUID
    use: Hash


class ProgramEvidence(ProgramUsage):
    read_id: UUID
    digest: Hash
    name: str
    version: str
    entry: str
    purpose: UsageLabel
    trigger: UsageLabel | None


class ProgramRequirement(ProgramSelection):
    purpose: UsageLabel
    # Explicit null means required for this use. Otherwise the owner must
    # review the condition before approving this particular call.
    trigger: UsageLabel | None

    @field_validator("purpose", "trigger", "entry")
    @classmethod
    def usage(cls, value: str | None) -> str | None:
        if value is not None and (value != value.strip() or not value.isprintable()):
            raise ValueError("Describe the program entry, purpose and condition")
        return value


def _unique(items: list[ProgramRequirement]):
    uses = set()
    pins = {}
    for item in items:
        pin = (item.source_id, item.version)
        identity = (item.digest, item.contract_digest)
        if pins.setdefault(pin, identity) != identity:
            raise ValueError(
                "Conflicting content or interface for the same program version"
            )
        usage = (pin, item.entry, item.purpose, item.trigger)
        if usage in uses:
            raise ValueError("Repeated use of this program entry")
        uses.add(usage)
    return items


ProgramRequirements = Annotated[
    list[ProgramRequirement], Field(max_length=30), AfterValidator(_unique)
]


class EditionProgram(ProgramPin):
    """A historical dependency without an entry is evidence only."""

    purpose: UsageLabel
    entry: str | None = Field(min_length=1, max_length=200)
    trigger: UsageLabel | None
    origin: Literal["declared", "confirmed"]
    suggestion: SuggestionEvidence | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @model_validator(mode="before")
    @classmethod
    def historical(cls, value: object) -> object:
        # Return an explicit unresolved state even on exclude_unset read routes.
        if isinstance(value, dict) and not {"entry", "trigger"}.intersection(value):
            return {**value, "entry": None, "trigger": None}
        return value


class ProgramOption(ProgramSelection):
    name: str
    purpose: str


class ProgramMatch(ProgramPin):
    entry: str | None
    status: Literal["matched", "unavailable", "different", "review"]
    name: str | None = None


class SkillPrograms:
    def __init__(self, sources=()):
        self._options = {}
        self._versions = set()
        for source in sources:
            row = RegisteredSource.model_validate(source)
            contract = row.program_contract
            if contract is None:
                continue
            self._versions.add((row.source_id, row.version))
            pin = row.program_pin().model_dump()
            for entry in contract.entries():
                self._options[row.source_id, row.version, entry] = ProgramOption(
                    **pin,
                    name=row.name,
                    entry=entry,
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
            key = entry.get("entry")
            option = self._options.get((pin.source_id, pin.version, key))
            if not key or "trigger" not in entry:
                status = "review"
            elif (pin.source_id, pin.version) not in self._versions:
                status = "unavailable"
            elif (
                not option
                or option.digest != pin.digest
                or option.contract_digest != pin.contract_digest
            ):
                status = "different"
            else:
                status = "matched"
            result.append(
                ProgramMatch(
                    **pin.model_dump(),
                    entry=key,
                    status=status,
                    name=option.name if option and status == "matched" else None,
                ).model_dump(mode="json")
            )
        return result
