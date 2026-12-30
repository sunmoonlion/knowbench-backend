"""One owner-confirmed expert schedule, with optional single-period output release."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import Field

from app.application.ports.expert_materials import DutyOutputs
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.find_expert import QUESTION_CHARS
from app.application.workbench.outputs import task_ref
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.formal_execution import host_snapshot
from app.domain.workbench.formal_method_generated import MethodRef, Strict, ValueSlot
from app.domain.workbench.match_budget import MatchBudget
from app.domain.workbench.ordinary_expert import CONFIRMED, ConsumerPlan

if TYPE_CHECKING:
    from app.application.workbench.find_expert import FindExpertService


class DutyConfig(Strict):
    match_budget: MatchBudget
    instruction: str = Field(
        min_length=1,
        max_length=QUESTION_CHARS - len("\n9999-12-31T23:59:59.999999+00:00"),
        pattern=r"\S",
    )
    interval_hours: int = Field(strict=True, ge=1)
    value_slot: str | None = Field(default=None, min_length=1, max_length=100)
    output: str | None = Field(min_length=1, max_length=100)


class ConfirmDutyBudget(Strict):
    match_budget: MatchBudget
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


def budget_revision(row: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        f"{row['origin']}/{row['state_revision']}".encode()
    ).hexdigest()


class ReleaseOutput(Strict):
    execution_id: UUID
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class ApproveOutput(ReleaseOutput):
    artifact: UUID
    version: int = Field(strict=True, ge=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    output: str = Field(min_length=1, max_length=100)


RELEASE = "task/duty_output_decision"


def delivery_pin(artifact: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "artifact": str(artifact["id"]),
        "version": artifact["version"],
        "sha256": artifact["digest"],
    }


def value_slots(plan: ConsumerPlan, value: Any) -> list[str]:
    from app.application.workbench.ordinary_material import declared_material_slots

    method = plan.draft.definition
    unavailable = set(declared_material_slots(method)) | set(plan.materials)
    return sorted(
        k
        for k, v in method.interfaces()["inputs"].items()
        if k not in unavailable and ValueSlot.model_validate(v["slot"]).accepts(value)
    )


def delivery_choices(
    task: Mapping[str, Any], artifact: Mapping[str, Any]
) -> dict[str, Any] | None:
    plan = host_snapshot(task)
    if not isinstance(plan, ConsumerPlan) or plan.temporary:
        return None
    return {
        **delivery_pin(artifact),
        "slots": {
            name: value_slots(plan, value)
            for name, value in artifact["content"].items()
            if value not in (None, "")
        },
    }


def next_period(start: datetime, hours: int) -> datetime:
    try:
        return start.astimezone(UTC) + timedelta(hours=hours)
    except OverflowError as exc:
        raise StaleStateVersion(
            "The next period exceeds the supported date range"
        ) from exc


async def outstanding_input(
    repo: WorkbenchStore, owner: str, row: Mapping[str, Any], *, lock: bool = False
) -> dict[str, Any] | None:
    """An accepted commission can still lose its input until execution is confirmed."""
    if (
        row["approved"]
        or row["origin"] == row["current_match"]
        or not row["config"].get("output")
    ):
        return None
    match_id = str(row["current_match"])
    task = await repo.get_task(match_id, owner_actor_id=owner, for_update=lock)
    link = task["original_input"]["input"].get("followup") or {}
    prior = link.get("released")
    if not prior or "material" in prior or prior.get("origin") != str(row["origin"]):
        return None
    decision = await repo.latest_task_payload(str(row["origin"]), RELEASE)
    if (
        not decision
        or decision["approval"] != prior
        or await repo.latest_task_payload(match_id, CONFIRMED)
    ):
        return None
    return prior


async def view(
    repo: WorkbenchStore, owner: str, row: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "origin": str(row["origin"]),
        "current_match": str(row["current_match"]),
        "config": row["config"],
        "config_revision": row["config_revision"],
        "revision": budget_revision(row),
        "approved": row["approved"],
        "outstanding_input": await outstanding_input(repo, owner, row),
        "paused": row["paused"],
        "next_at": row["next_at"].isoformat(),
        "problem": row["problem"],
    }


async def current_delivery(
    repo: WorkbenchStore, owner: str, match_id: str
) -> tuple[dict[str, Any], ConsumerPlan, dict[str, Any]]:
    match = await repo.get_task(match_id, owner_actor_id=owner)
    receipt = await repo.latest_task_payload(match_id, CONFIRMED)
    if not receipt:
        raise StaleStateVersion(
            "Confirm and complete the original expert request first"
        )
    task = await repo.get_task(receipt["task_id"], owner_actor_id=owner)
    plan = host_snapshot(task)
    if (
        not isinstance(plan, ConsumerPlan)
        or plan.temporary
        or str(plan.match_task_id) != match_id
        or task["state"] != "SUCCEEDED"
        or str(task["session_id"]) != str(match["session_id"])
    ):
        raise StaleStateVersion("A completed published expert version is required")
    delivery = await repo.get_artifact(
        task_id=str(task["id"]), name="expert_delivery", version=1
    )
    if not delivery or delivery["id"] != task["terminal_result_ref"]:
        raise StaleStateVersion("The accepted delivery is missing")
    return task, plan, delivery


async def configure(
    service: FindExpertService, owner: str, origin: str, body: DutyConfig
) -> dict[str, Any] | None:
    repo = service.repo
    async with repo.transaction():
        task = await repo.get_task(origin, owner_actor_id=owner)
        await repo.get_project(
            str(task["project_id"]), owner_actor_id=owner, for_update=True
        )
        await repo.get_task(origin, owner_actor_id=owner, for_update=True)
        task, plan, delivery = await current_delivery(repo, owner, origin)
        if body.output is not None and delivery["content"].get(body.output) in (
            None,
            "",
        ):
            raise StaleStateVersion("Choose a delivered output")
        if body.value_slot and (
            body.output is None
            or body.value_slot
            not in value_slots(plan, delivery["content"][body.output])
        ):
            raise StaleStateVersion("Check the receiving input and its type")
        config = {
            **body.model_dump(),
            "reference": plan.reference.model_dump(mode="json"),
        }
        row = await repo.duty(origin, lock=True)
        if row:
            if row["config"] != config:
                raise StaleStateVersion("This request already has a different duty")
        else:
            await repo.create_duty(
                origin, config, next_period(service.now(), body.interval_hours)
            )
        return await view(repo, owner, await repo.duty(origin))


async def decide_output(
    service: FindExpertService, owner: str, origin: str, body: ReleaseOutput
) -> dict[str, Any] | None:
    """Record only the right to bind one field next period. Never transfer bytes."""
    repo = service.repo
    async with repo.transaction():
        parent = await repo.get_task(origin, owner_actor_id=owner)
        project = await repo.get_project(
            str(parent["project_id"]), owner_actor_id=owner, for_update=True
        )
        row = await repo.duty(origin, lock=True)
        if not row:
            raise NotFound("No such duty")
        execution = str(body.execution_id)
        prior = row["approved"]
        decision = None
        if isinstance(body, ApproveOutput):
            config = row["config"]
            if row["paused"] or project["archived_at"] or config.get("material_slot"):
                raise StaleStateVersion("Review the duty and its receiving input")
            task, plan, artifact = await current_delivery(
                repo, owner, str(row["current_match"])
            )
            if (
                str(task["id"]) != execution
                or plan.reference.model_dump(mode="json") != config["reference"]
                or body.model_dump(
                    mode="json", include={"artifact", "version", "sha256"}
                )
                != delivery_pin(artifact)
                or config["output"] != body.output
                or body.output not in artifact["content"]
            ):
                raise StaleStateVersion("Review the current delivery first")
            slot = config.get("value_slot")
            value = artifact["content"][body.output]
            if (
                value is None
                or value == ""
                or (slot and slot not in value_slots(plan, value))
            ):
                raise StaleStateVersion("Delivery cannot supply this input")
            decision = {
                **delivery_pin(artifact),
                "output": body.output,
                "execution": execution,
                "value_slot": slot,
                "period": row["next_at"].astimezone(UTC).isoformat(),
                "origin": origin,
                "revision": body.revision,
            }
            if prior == decision:
                return await view(repo, owner, row)
            if prior:
                raise StaleStateVersion("Check the current release")
        else:
            revocable = prior or await outstanding_input(repo, owner, row, lock=True)
            if not revocable or revocable["execution"] != execution:
                raise StaleStateVersion("Check the released delivery first")
        if body.revision != budget_revision(row):
            raise StaleStateVersion("The duty has changed")
        await repo.approve_duty_output(origin, decision)
        await repo.append_event(
            session_id=str(parent["session_id"]),
            task_id=origin,
            kind="task",
            event_type=RELEASE,
            payload={"execution": execution, "approval": decision},
        )
        return await view(repo, owner, await repo.duty(origin))


async def released_value(
    repo: WorkbenchStore, owner: str, match_id: str, period: str, prior: dict[str, Any]
) -> Any:
    task, plan, artifact = await current_delivery(repo, owner, match_id)
    event = await repo.latest_task_payload(prior["origin"], RELEASE)
    value = artifact["content"].get(prior["output"])
    if (
        not event
        or event["approval"] != prior
        or str(task["id"]) != prior["execution"]
        or period != prior["period"]
        or any(prior[k] != v for k, v in delivery_pin(artifact).items())
        or value is None
        or (prior["value_slot"] and prior["value_slot"] not in value_slots(plan, value))
    ):
        raise StaleStateVersion("The released workspace version is unavailable")
    return value


async def confirm_budget(
    service: FindExpertService, owner: str, origin: str, body: ConfirmDutyBudget
) -> dict[str, Any] | None:
    repo = service.repo
    async with repo.transaction():
        task = await repo.get_task(origin, owner_actor_id=owner)
        project = await repo.get_project(
            str(task["project_id"]), owner_actor_id=owner, for_update=True
        )
        row = await repo.duty(origin, lock=True)
        if not row or project["archived_at"]:
            raise NotFound("No such duty")
        confirmed = row["config"]["match_budget"]
        cap = body.match_budget.model_dump(mode="json")
        if confirmed == cap:
            return await view(repo, owner, row)
        if confirmed or not row["paused"] or body.revision != budget_revision(row):
            raise StaleStateVersion("Check the original periodic matching cap")
        await repo.confirm_duty_budget(origin, cap)
        return await view(repo, owner, await repo.duty(origin))


async def set_paused(
    service: FindExpertService, owner: str, origin: str, paused: bool
) -> dict[str, Any] | None:
    repo = service.repo
    async with repo.transaction():
        await repo.get_task(origin, owner_actor_id=owner)
        row = await repo.duty(origin, lock=True)
        if not row:
            raise NotFound("No such duty")
        if not paused and not row["config"]["match_budget"]:
            raise StaleStateVersion("Confirm the matching cap before resuming")
        await repo.pause_duty(origin, paused)
        return await view(repo, owner, await repo.duty(origin))


async def check_released_output(
    library: DutyOutputs, subject: str, prior: dict[str, Any]
) -> None:
    live = await library.find_output(
        beneficiary=subject,
        task_ref=task_ref(prior["execution"]),
        run_ref=prior["artifact"],
        name=prior["output"] + ".txt",
        require_available=True,
    )
    if live != prior["material"]:
        raise StaleStateVersion("The released material version is unavailable")


async def wake(
    service: FindExpertService,
    owner: str,
    origin: str,
    period: datetime,
    library: DutyOutputs,
    *,
    observed_revision: str | None = None,
) -> dict[str, Any] | None:
    repo = service.repo
    period = period.astimezone(UTC)
    nonce = f"duty:{origin}:{period.isoformat()}"
    async with repo.transaction():
        task = await repo.get_task(origin, owner_actor_id=owner)
        await repo.get_project(
            str(task["project_id"]), owner_actor_id=owner, for_update=True
        )
        row = await repo.duty(origin, lock=True)
        if (
            not row
            or row["paused"]
            or (
                observed_revision is not None
                and row["state_revision"] != observed_revision
            )
            or row["next_at"] != period
            or period > service.now()
            or (not row["approved"] and row["config"].get("output", "") is not None)
        ):
            return None
        config, prior = row["config"], row["approved"]
        # A committed commission wins over changed terms or an unavailable directory.
        # Never reinterpret a client-supplied nonce as a schedule receipt.
        following = next_period(period, config["interval_hours"])
        if accepted := await service.received_request(owner, nonce):
            payload = accepted["original_input"]["input"]
            link = payload.get("followup") or {}
            if (
                accepted["project_id"] != task["project_id"]
                or link.get("kind") != "duty"
                or link.get("origin") != origin
                or link.get("period") != period.isoformat()
                or link.get("previous") != str(row["current_match"])
                or payload.get("reference") != config["reference"]
                or not 0 < link.get("config_revision", 0) <= row["config_revision"]
            ):
                raise StaleStateVersion("Check the prior commission for this window")
            await repo.advance_duty(origin, str(accepted["id"]), following)
            return {
                "task_id": str(accepted["id"]),
                "session_id": str(accepted["session_id"]),
            }
        if not config["match_budget"]:
            raise StaleStateVersion("Confirm a matching cap before scheduling")
        cap = MatchBudget.model_validate(config["match_budget"])
        ref = MethodRef.model_validate(config["reference"])
        subject = await repo.subject_of_actor(owner)
        if prior and "material" not in prior:
            await released_value(
                repo, owner, str(row["current_match"]), period.isoformat(), prior
            )
        if not prior:
            # No carry-over is explicit. Wait for the previous commission to finish.
            _, plan, _ = await current_delivery(repo, owner, str(row["current_match"]))
            if plan.reference != ref:
                raise StaleStateVersion("The duty expert has changed")
    if prior and "material" in prior:
        if not subject:
            raise NotFound("No such owner")
        await check_released_output(library, subject, prior)
    if service.formal_registry is None:
        raise StaleStateVersion("The expert directory is unavailable")
    definitions = await service.formal_registry.planning_definitions(
        owner, [ref], experts_only=True
    )
    if ref not in definitions:
        raise StaleStateVersion("Use of this duty's expert version has been revoked")
    declaration = service.formal_registry.public_declaration(ref, definitions[ref])
    async with repo.transaction():
        await repo.get_project(
            str(task["project_id"]), owner_actor_id=owner, for_update=True
        )
        latest = await repo.duty(origin, lock=True)
        if not latest or latest["state_revision"] != row["state_revision"]:
            return None
        made = await service.start(
            owner_actor_id=owner,
            project_id=str(task["project_id"]),
            question=config["instruction"] + "\n" + period.isoformat(),
            idempotency_key=nonce,
            reference=ref,
            budget_limit=Decimal(cap.limit),
            match_contract="knowbench/expert-match/v5",
            source_session=task["original_input"]["input"].get("source_session"),
            followup={
                "kind": "duty",
                "origin": origin,
                "config_revision": row["config_revision"],
                "previous": str(row["current_match"]),
                "period": period.isoformat(),
                **({"released": prior} if prior else {}),
                "material_slot": config.get("material_slot"),
            },
            checked_directory={"items": [declaration], "more": False},
        )
        await repo.advance_duty(origin, made["task_id"], following)
        return made
