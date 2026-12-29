"""Isolated sample approvals and immutable program execution records."""

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, ValidationError, field_validator

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.conversation_programs import ProgramPick
from app.domain.workbench.formal_method_execution_generated import (
    bounded_json,
)
from app.domain.workbench.formal_method_generated import Strict
from app.domain.workbench.method_capabilities import TrialComparison, TrialState
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_drafts import DraftSource, DraftTarget, ProgramSource
from app.domain.workbench.program_inbox import OriginalPin, OriginalRef, TrialOriginal
from app.domain.workbench.script_contract_generated import (
    ExactPython,
    ProgramImage,
    ReceivedInput,
    RequestedPython,
    ScriptCapture,
)
from app.domain.workbench.script_io import ProgramFailure
from app.domain.workbench.skill_programs import ProgramEvidence
from app.domain.workbench.tool_schema import check_contract_document

PACK_SOURCE = "registry-source"
PROGRAM_TRIAL = "program-trial"
PROGRAM_TURN = "turn-program"
PROGRAM_TASKS = (PACK_SOURCE, PROGRAM_TRIAL, PROGRAM_TURN)


class TrialUnavailable(CapabilityError):
    code = "program_trial_unavailable"


class InvalidExpectation(CapabilityError):
    code = "program_trial_expected_invalid"


class InvalidTrialInput(CapabilityError):
    code = "program_trial_input_invalid"


class _TrialEntry(Strict):
    entry_key: str | None = Field(
        default=None,
        pattern=r"^(?:script_file|cli|function:[A-Za-z][A-Za-z0-9_]{0,99})$",
        exclude_if=lambda value: value is None,
    )


class _Sample(_TrialEntry):
    trial_id: UUID
    arguments: dict[str, Any]
    expected: dict[str, Any] | None = None

    @field_validator("arguments", "expected")
    @classmethod
    def bounded_sample(cls, value):
        if value is not None:
            bounded_json(value)
            check_contract_document(value)
        return value


class TrialSample(ProgramTarget, _Sample):
    originals: list[OriginalRef] = Field(default_factory=list, max_length=7)

    @field_validator("originals")
    @classmethod
    def distinct_claims(cls, value):
        if len({f.call_id for f in value}) != len(value):
            raise ValueError("Duplicate original")
        return value


class DraftSample(DraftTarget, _Sample):
    pass


class DraftApproval(DraftSample):
    basis: str = Field(pattern=r"^[a-f0-9]{64}$")


class TrialApproval(TrialSample):
    basis: str = Field(pattern=r"^[a-f0-9]{64}$")


def trial_target(ref) -> ProgramTarget | DraftTarget:
    if isinstance(ref, DraftTarget):
        return ref.pin()
    return ProgramTarget(
        source_id=ref.source_id, version=ref.version, digest=ref.digest
    )


class TrialScope(_TrialEntry):
    platform_basis: str | None = Field(default=None, exclude_if=lambda v: v is None)
    originals: list[OriginalPin] = Field(
        default_factory=list, max_length=7, exclude_if=lambda value: not value
    )
    trial_id: UUID
    sandbox: UUID
    revision: UUID
    expected: dict[str, Any] | None
    basis: str = Field(pattern=r"^[a-f0-9]{64}$")


class TrialOffer(_TrialEntry):
    originals: list[OriginalPin] = Field(
        default_factory=list, max_length=7, exclude_if=lambda value: not value
    )
    trial_id: UUID
    basis: str
    maximum: str
    maximum_seconds: int
    per_container_second: str
    currency: Literal["CNY"]
    payment: Literal["budget", "simulation"]
    environment: str
    revision: int
    program_epoch: int


class TrialStop(Strict):
    attempt_id: UUID | None


TrialFailure = ProgramFailure | Literal["authority", "execution", "unconfirmed"]


class TrialEnvironment(Strict):
    """Return the observed interpreter and verified identity, never the image or packages."""

    version: ExactPython
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class TrialReceipt(_TrialEntry):
    # The editor consumes this schema before it can adopt a verified trial.
    # A capacity reservation has no execution or charge evidence yet.
    model_config = ConfigDict(
        json_schema_extra={
            "if": {"properties": {"waiting_for_capacity": {"const": True}}},
            "then": {
                "properties": {
                    "state": {"const": "queued"},
                    "attempt_id": {"type": "string"},
                    "comparison": {"enum": ["none", "pending"]},
                    "fee_confirmed": {"const": False},
                    **{
                        key: {"type": "null"}
                        for key in (
                            "verified_environment",
                            "received_inputs",
                            "actual",
                            "seconds",
                            "amount",
                            "failure",
                            "exit_code",
                            "capture",
                        )
                    },
                }
            },
        }
    )

    originals: list[TrialOriginal] = Field(
        default_factory=list, max_length=7, exclude_if=lambda value: not value
    )
    trial_id: UUID
    task_id: UUID
    attempt_id: UUID | None
    event_id: UUID | None
    created_at: AwareDatetime
    state: TrialState
    waiting_for_capacity: bool = Field(strict=True)
    source: ProgramTarget | DraftTarget
    entry: Literal["script_file", "cli", "function"]
    requested_python: RequestedPython
    verified_environment: TrialEnvironment | None
    arguments: dict[str, Any]
    expected: dict[str, Any] | None
    actual: dict[str, Any] | None
    comparison: TrialComparison
    amount: str | None
    fee_confirmed: bool
    seconds: str | None
    currency: Literal["CNY"]
    payment: Literal["budget", "simulation"]
    maximum: str
    failure: TrialFailure | None
    received_inputs: list[ReceivedInput] | None
    capture: ScriptCapture | None
    exit_code: int | None
    can_stop: bool
    has_older: bool


class ProgramTurn(Strict):
    skill: ProgramEvidence | None = Field(default=None, exclude_if=lambda v: v is None)
    call_id: UUID
    selection: ProgramPick
    selection_revision: int = Field(ge=0, strict=True)
    runtime: str = Field(pattern=r"^[a-f0-9]{64}$")
    invocation: dict[str, str]
    sandbox: UUID
    revision: UUID
    scene: Literal["chat", "work"]
    destination: str


class SourceTask(Strict):
    runtime_contract: Literal["knowbench/registry-source-task/v1"] = (
        "knowbench/registry-source-task/v1"
    )
    source: ProgramSource
    program_epoch: int = Field(
        default=0, ge=0, strict=True, exclude_if=lambda value: value == 0
    )
    program_image: ProgramImage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    arguments: dict[str, Any]
    budget_limit: Decimal
    quote: dict[str, Any]
    owner: UUID
    session_id: UUID
    turn: ProgramTurn | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    trial: TrialScope | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def entry_key(self):
        if self.turn:
            return self.turn.selection.entry_key
        return self.trial.entry_key if self.trial else None

    @property
    def origin(self):
        if self.turn:
            return PROGRAM_TURN
        return PROGRAM_TRIAL if self.trial else PACK_SOURCE

    @property
    def version(self):
        if isinstance(self.source, DraftSource):
            return f"draft-{self.source.revision}"
        return str(self.source.version)

    def approved_input(self) -> dict:
        return {
            "source": self.source.model_dump(mode="json"),
            "approval_digest": self.task_columns()["pack_digest"],
        }

    def script_intent(self, approval_digest: str) -> dict:
        return {
            "execution_kind": "registry_script",
            **({"entry_key": self.entry_key} if self.entry_key else {}),
            **(
                {
                    "program_turn": self.turn.model_dump(mode="json"),
                    "invocation": self.turn.invocation,
                    "runtime": self.turn.runtime,
                    "arguments": self.arguments,
                    "program_epoch": self.program_epoch,
                }
                if self.turn
                else {}
            ),
            **(
                {"program_image": self.program_image.model_dump(mode="json")}
                if self.program_image
                else {}
            ),
            "script_quote": self.quote,
            "source": self.source.model_dump(mode="json"),
            "approval_digest": approval_digest,
        }

    def registration(self):
        if isinstance(self.source, DraftSource):
            return {"registration_id": None, "registration_digest": None}
        return {
            "registration_id": str(self.source.source_id),
            "registration_digest": self.source.digest,
        }

    def matches_script_call(self, task: dict, call: dict) -> bool:
        """Only the result and cleanup state may change after approval."""
        detail = call.get("detail")
        if not isinstance(detail, dict) or any(
            call.get(key) != value for key, value in self.registration().items()
        ):
            return False
        approved = self.script_intent(task["pack_digest"])
        actual = {
            k: v
            for k, v in detail.items()
            if k not in {"result", "script_cleanup_pending"}
        }
        if self.turn:
            actual.pop("approval_token", None)
            return (
                str(call["id"]) == str(self.turn.call_id)
                and call["call_key"] == self.turn.invocation["key"]
                and call["digest"] == task["pack_digest"]
                and digest(actual) == digest(approved)
            )
        return call["digest"] == digest([str(task["id"]), approved]) and digest(
            actual
        ) == digest(approved)

    def task_columns(self):
        document = self.model_dump(mode="json")
        return {
            "pack_source": self.origin,
            "pack_snapshot": document,
            "pack_digest": digest(document),
        }

    @classmethod
    def load(cls, task):
        if (
            task["pack_source"] not in PROGRAM_TASKS
            or digest(task["pack_snapshot"]) != task["pack_digest"]
        ):
            raise CapabilityError("Registered source task snapshot changed")
        try:
            snap = cls.model_validate(task["pack_snapshot"])
        except ValidationError as exc:
            raise CapabilityError("Invalid registered source task") from exc
        if isinstance(snap.source, DraftSource) and (
            not snap.trial or snap.program_image is not None or snap.trial.originals
        ):
            raise CapabilityError(
                "Drafts require a private trial in the baseline environment"
            )
        if snap.turn or snap.trial:
            contract = snap.source.program_contract
            if not contract or (
                snap.entry_key not in contract.entries()
                if contract.alternatives
                else snap.entry_key is not None
            ):
                raise CapabilityError("Invalid program entry for this execution")
        if snap.turn and (
            snap.trial
            or task.get("profile_id") != PROGRAM_TURN
            or task.get("idempotency_key") != str(snap.turn.call_id)
            or snap.turn.invocation.get("session_id") != str(snap.session_id)
            or not snap.turn.invocation.get("key")
            or not snap.source.program_contract
            or digest(snap.task_columns()["pack_snapshot"]) != task["pack_digest"]
        ):
            raise CapabilityError("Invalid conversation program identity")
        if task["pack_source"] != snap.origin or (
            snap.trial
            and (
                task.get("profile_id") != PROGRAM_TRIAL
                or task.get("idempotency_key") != str(snap.trial.trial_id)
                or snap.source.kind != "script"
                or snap.source.program_contract is None
            )
        ):
            raise CapabilityError("Invalid program trial identity")
        if str(snap.owner) != str(task["owner_actor_id"]) or str(
            snap.session_id
        ) != str(task["session_id"]):
            raise CapabilityError("Source task belongs to another owner or session")
        return snap
