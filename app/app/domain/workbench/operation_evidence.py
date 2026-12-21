"""Validate the frozen action that actually belongs to a particular attempt."""

from dataclasses import dataclass
from typing import Literal

from pydantic import TypeAdapter

from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_adapter import matches_retained_tool
from app.domain.workbench.formal_host import validate_host_call
from app.domain.workbench.formal_method_admission_generated import FormalMethodSource
from app.domain.workbench.program_drafts import ProgramSource
from app.domain.workbench.source_tasks import PROGRAM_TASKS, SourceTask

OperationStatus = Literal[
    "awaiting_approval",
    "pending_dispatch",
    "not_dispatched",
    "dispatching",
    "succeeded",
    "failed",
    "declined",
    "cancelled",
    "expired",
    "unknown",
]
_OPERATION_STATUS = TypeAdapter(OperationStatus)


@dataclass(frozen=True)
class OperationEvidence:
    status: OperationStatus
    source: ProgramSource | FormalMethodSource


def operation_evidence(
    task: dict, attempt: dict, call: dict | None
) -> OperationEvidence | None:
    """Keep the platform receipt separate from native items and task outcomes."""
    try:
        refs = attempt.get("refs") or {}
        tid = str(task["id"])
        if not call or call["id"] != refs.get("capability_call_id"):
            return None
        if task["pack_source"] in PROGRAM_TASKS:
            snapshot = SourceTask.load(task)
            source = snapshot.source
            if (
                snapshot.source.kind != "script"
                or call["parent_call_id"] is not None
                or digest(task["original_input"]["input"])
                != digest(snapshot.approved_input())
                or attempt["step_id"] != "direct"
                or attempt["step_version"]
                != snapshot.source.digest.removeprefix("sha256:")
                or (
                    not snapshot.turn
                    and call["call_key"] != snapshot.origin + ":" + tid
                )
                or (
                    snapshot.turn
                    and refs.get("conversation_program_id")
                    != str(snapshot.turn.call_id)
                )
                or (
                    snapshot.trial
                    and refs.get("program_trial_id") != str(snapshot.trial.trial_id)
                )
                or not snapshot.matches_script_call(task, call)
            ):
                return None
        else:
            if (
                call["parent_kind"] != "method"
                or call["parent_origin"] != "method"
                or not call["registration_digest"]
                or not call["registration_id"]
            ):
                return None
            if method := refs.get("method_call_id"):
                if call["parent_call_id"] != method:
                    return None
            elif call["ancestor_id"] is not None or call["parent_key"] != "task:" + tid:
                return None
            source = validate_host_call(task, attempt, call)
            if not matches_retained_tool(call, source):
                return None
        return OperationEvidence(
            _OPERATION_STATUS.validate_python(call["status"], strict=True), source
        )
    except (
        WorkbenchError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        StopIteration,
    ):
        # Old or incomplete evidence is not a reason to re-run a call.
        return None
