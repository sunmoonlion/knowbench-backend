"""Program evidence is scoped to the single original attempt approved for sharing."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text

from app.application.dto.runtime_issue import ProgramCheck, ReportedProgram
from app.application.workbench import program_interventions
from app.application.workbench.formal_methods import FormalMethods
from app.application.workbench.program_environment_requests import selected_image
from app.application.workbench.script_usage import script_reading
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_execution import host_snapshot
from app.domain.workbench.formal_method_admission_generated import FormalMethodSource
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.operation_evidence import operation_evidence
from app.domain.workbench.ordinary_expert import ConsumerPlan
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_execution import program_environment
from app.domain.workbench.registry_sources import ProgramContract, RegisteredSource
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ResolvedScriptEnvironment,
    program_baseline,
)
from app.infrastructure.workbench.owner_visibility import program_trial_scope
from app.infrastructure.workbench.repository import WorkbenchRepository
from core.config import get_settings


@dataclass(frozen=True)
class MethodUse:
    root: MethodRef
    leaf: MethodRef
    temporary: bool


@dataclass(frozen=True)
class ProgramObservation:
    actor: UUID
    owner: UUID
    target: ProgramTarget
    image: ProgramImage | None
    scope: dict[str, str]
    receipt: ReportedProgram
    source: RegisteredSource | FormalMethodSource
    method: MethodUse | None


def _outcome(status, result, fingerprint):
    # Starting a container, reserving funds, or having a frozen binding does
    # not prove the program received its inputs. Require the result frame.
    if status in {
        "awaiting_approval",
        "pending_dispatch",
        "not_dispatched",
        "declined",
        "expired",
    }:
        return "not_sent", None
    if status in {"succeeded", "failed"} and isinstance(result, dict):
        try:
            actual = ResolvedScriptEnvironment.model_validate(result.get("environment"))
        except ValueError:
            return "unverified", None
        timed_out, code = result.get("timed_out"), result.get("exit_code")
        if (
            actual.fingerprint == fingerprint
            and type(timed_out) is bool
            and (type(code) is int or (timed_out and code is None))
            and (timed_out or code != 0) == (status == "failed")
            and result.get("isError") is (status == "failed")
        ):
            return status, actual.version
    return "unverified", None


async def evidence_repository(db, actor, task_id):
    """Limit internal session access to an owner's program trial being reported."""
    trial = task_id and await db.scalar(
        text(f"""
        SELECT 1 FROM workbench_tasks t JOIN workbench_sessions s ON s.id=t.session_id
        WHERE t.owner_actor_id=:actor AND t.id=:tid AND {program_trial_scope("t", "s")}
        """),
        dict(actor=actor, tid=task_id),
    )
    return WorkbenchRepository(db, browser_view=not trial)


async def observe_program(db, actor, task_id, attempt_id, *, expected_status=None):
    repo = await evidence_repository(db, actor, task_id)
    args = str(actor), str(task_id), str(attempt_id)
    call = await repo.attempt_operation(*args)
    if (
        not call
        or not isinstance(call.get("detail"), dict)
        or call["detail"].get("execution_kind")
        not in {
            "registry_script",
            "formal_script",
        }
    ):
        return None
    task = await repo.get_task(str(task_id), owner_actor_id=str(actor))
    attempt = await repo.get_attempt(str(attempt_id))
    evidence = operation_evidence(task, attempt, call)
    if not evidence or (expected_status and evidence.status != expected_status):
        return None
    source, details = evidence.source, call["detail"]
    try:
        image = (
            ProgramImage.model_validate(details["program_image"])
            if "program_image" in details
            else None
        )
        method = None
        if isinstance(source, RegisteredSource):
            if not source.program_contract:
                return None
            program_environment(source.program_contract.environment, image)
            contract = source.program_contract
            owner = UUID(str(actor))
            target = ProgramTarget(
                source_id=source.source_id, version=source.version, digest=source.digest
            )
            origin = "direct"
        else:
            if source.kind != "registered_script" or details.get(
                "registered_source"
            ) != source.model_dump(mode="json"):
                return None
            owner = UUID(details["registered_source_owner"])
            target = ProgramTarget(
                source_id=UUID(source.source),
                version=int(source.version),
                digest=source.digest,
            )
            origin = "method"
            # An original receipt survives disabling the version for new calls.
            revision = await repo.program_control(owner, target)
            if not revision.program_contract:
                return None
            contract = ProgramContract.model_validate(revision.program_contract)
            plan = host_snapshot(task)
            if isinstance(plan, ConsumerPlan) and plan.dependencies:
                method = MethodUse(
                    plan.reference,
                    MethodRef.model_validate(attempt["refs"]["reference"]),
                    plan.temporary,
                )
        result, python = _outcome(
            evidence.status,
            details.get("result"),
            (image or program_baseline()).fingerprint(),
        )
        entry = contract.resolve_entry(
            details.get("entry_key")
            if isinstance(source, RegisteredSource)
            else source.entry
        )
        expected = None if entry.kind == "script_file" else entry.fingerprint()
        if python and details["result"].get("invocation_fingerprint") != expected:
            result, python = "unverified", None
        reading = await script_reading(repo, task, attempt, call)
        receipt = ReportedProgram(
            call_id=UUID(str(call["id"])),
            version=target.version,
            origin=origin,
            entry=entry.kind,
            result=result,
            python=python,
            usage=reading.usage if reading else None,
        )
        # A late receipt may change the outcome, never the original binding.
        binding = digest(
            [
                *args,
                str(receipt.call_id),
                call["digest"],
                str(owner),
                target.model_dump(mode="json"),
            ]
        )
        return ProgramObservation(
            UUID(str(actor)),
            owner,
            target,
            image,
            {"attempt": str(attempt_id), "binding": binding},
            receipt,
            source,
            method,
        )
    except (TypeError, ValueError, KeyError, WorkbenchError):
        return None


async def reported_program(db, issue):
    scope = issue.facts.get("program_scope")
    shared = (issue.facts.get("execution") or {}).get("program")
    if (
        not issue.task_id
        or issue.closed_at
        or not isinstance(scope, dict)
        or not isinstance(scope.get("attempt"), str)
        or not shared
    ):
        return None
    try:
        observed = await observe_program(
            db, issue.owner_id, issue.task_id, UUID(scope["attempt"])
        )
        if not observed or observed.scope != scope:
            return None
        original = ReportedProgram.model_validate(shared)
        if any(
            getattr(original, field) != getattr(observed.receipt, field)
            for field in ("call_id", "origin", "version", "entry")
        ):
            return None
        # Consent for a previous report covers exactly the fields shared in
        # its preview, even when the current service can prove more.
        if original.usage is None:
            observed.receipt.usage = None
        return observed
    except (TypeError, ValueError, KeyError, WorkbenchError):
        return None


async def _eligibility(repo, observed: ProgramObservation):
    # A personal program check gives no authority to inspect a publisher's
    # assets or to make a fresh market request on the customer's behalf.
    if observed.actor != observed.owner:
        return "unverified"
    row = await repo.program_control(observed.owner, observed.target)
    if row.withdrawn_at:
        return "withdrawn"
    if row.environment_suspended_at:
        return "environment_suspended"
    if row.suspended_at:
        return "suspended"
    if row.disabled_at:
        return "disabled"
    if not row.verified or not row.program_contract:
        return "unverified"
    contract = ProgramContract.model_validate(row.program_contract)
    if isinstance(observed.source, RegisteredSource):
        if (
            contract != observed.source.program_contract
            or row.name != observed.source.name
        ):
            return "unverified"
    else:
        use = observed.method
        if not use:
            return "unverified"
        provider, _, _ = await FormalMethods(repo).registry.leaf_source_authority(
            str(observed.actor),
            None,
            use.root,
            use.leaf,
            observed.source,
            temporary=use.temporary,
        )
        if provider != str(observed.owner):
            return "unverified"
    program_environment(contract.environment, observed.image)
    if observed.image:
        image = await selected_image(
            repo,
            get_settings().workbench_program_access,
            observed.actor,
            observed.owner,
            observed.target,
            contract.environment,
            lock=False,
        )
        if image != observed.image:
            return "environment"
    return "method" if observed.method else "eligible"


async def check_reported_program(db, issue, actor=None):
    observed = await reported_program(db, issue)
    if not observed:
        return None
    repo = WorkbenchRepository(db)
    plans = []
    try:
        access = await _eligibility(repo, observed)
        if actor:
            for environment in (False, True):
                plan = await program_interventions.review(
                    repo,
                    get_settings().workbench_program_interventions,
                    actor,
                    issue,
                    observed,
                    environment=environment,
                )
                if plan:
                    plans.append(plan.preview)
    except (ValueError, WorkbenchError):
        access = "unverified"
    return ProgramCheck(
        checked_at=datetime.now(UTC),
        receipt=observed.receipt,
        access=access,
        interventions=plans,
    )
