"""Review an installation before changing availability or returning to a retained edition."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.execution_plan import display_for_task
from app.application.workbench.resource_permissions import managed_steps, path_status
from app.application.workbench.skill_versions import current, edition, pin
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.skill_changes import (
    Action,
    SkillChange,
    SkillImpact,
    SkillReceipt,
    SkillUse,
)
from app.domain.workbench.skill_impact import skill_uses
from app.domain.workbench.skill_package import delivery_files

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def _selected_uses(
    svc: Capabilities,
    owner: str,
    tasks: list[dict[str, Any]],
    editions: list[dict[str, Any]],
) -> tuple[dict[tuple[str, str, str], dict[str, Any]], list[tuple[str, str, str]]]:
    """Recheck only remaining confirmed choices. Never reissue a task permission."""
    if not tasks:
        return {}, []
    assets = await svc.repo.capability_assets(owner)
    versions = {row["id"]: row["detail"]["version"] for row in editions}
    uses, decisions = {}, []
    for task in tasks:
        pack = await display_for_task(svc.repo, task)
        cursor = int(task["current_step"])
        if pack is None or not 0 <= cursor <= len(pack.workflow):
            raise CapabilityError("Cannot verify the selected Skill steps")
        attempt = None
        if task["active_attempt_id"]:
            if not task["attempt_status"]:
                raise CapabilityError("Cannot verify the current step")
            attempt = dict(
                step_id=task["attempt_step"],
                status=task["attempt_status"],
                refs=task["attempt_refs"],
            )
        for i, step, scope in managed_steps(task, pack.workflow, attempt):
            entry = task["bindings"].get(scope["context"])
            if not entry or i < cursor:
                continue
            state = await path_status(svc, owner, scope, entry, assets)
            if state in ("withdrawn", "refused"):
                continue
            decisions.append((scope["context"], entry["decision_id"], state))
            for asset in entry["skills"]:
                if asset in versions:
                    uses[task["id"], step.step_id, asset] = dict(
                        task_id=task["id"],
                        session_id=task["session_id"],
                        call_id=None,
                        step=f"{step.title} · {step.step_id}",
                        asset_id=asset,
                        version=versions[asset],
                        status="selected" if state == "active" else "review_required",
                    )
    return uses, decisions


async def preview(
    svc: Capabilities,
    owner: str,
    asset_id: str,
    action: Action,
    target: UUID | None = None,
    *,
    lock: bool = False,
) -> tuple[SkillImpact, dict[str, Any], list[dict[str, Any]]]:
    repo = svc.repo
    rows = await repo.skill_editions(owner, asset_id, lock=lock)
    head = current(rows)
    if head["id"] != str(asset_id):
        raise StaleStateVersion("Review the current edition")
    if (
        action == "enable"
        and head["status"] != "disabled"
        or action == "disable"
        and head["status"] != "active"
    ):
        raise StaleStateVersion("Review Skill availability")
    if action in ("follow", "unfollow") and (
        not head["source_url"]
        or head["tracking"] == (action == "follow")
        or action == "follow"
        and head["status"] != "active"
    ):
        raise StaleStateVersion("Check tracking on this repository first")
    target_id = str(target or asset_id)
    if (target_id != str(asset_id)) != (action == "switch") or not any(
        r["id"] == target_id for r in rows
    ):
        raise CapabilityError("Choose a retained edition from this installation")
    if any(r["status"] != head["status"] for r in rows):
        raise StaleStateVersion("Review the installation state")
    installation = head["installation_id"]
    affected = await repo.skill_references(owner, installation)
    tasks = affected.pop("formal")
    planned = affected.pop("selected")
    selected, decisions = await _selected_uses(svc, owner, planned, rows)
    # A call can finish before its step advances. Keep the receipt in that interval.
    calls = await repo.skill_calls(
        owner,
        installation,
        active_attempts=tuple(
            task["active_attempt_id"]
            for task in tasks + planned
            if task["active_attempt_id"]
        ),
    )
    affected["uses"] = skill_uses(tasks, rows, calls, selected)
    result = SkillImpact.model_validate(
        dict(pin=pin(head), target=target_id, action=action, basis="", **affected)
    )
    result.basis = digest(
        [
            str(owner),
            result.model_dump(mode="json"),
            decisions,
            [(edition(r), r["revision"], r["status"]) for r in rows],
        ]
    )
    return result, head, rows


async def receipt(
    repo: WorkbenchStore, owner: str, operation: UUID, proof: str | None = None
) -> SkillReceipt | None:
    saved = await repo.skill_decision(owner, operation)
    if saved is None:
        if proof is None:
            raise NotFound("Skill decision not found")
        return None
    if proof is not None and proof != saved["proof"]:
        raise IdempotencyConflict("Review the original Skill decision")
    uses = saved["evidence"].get("uses", [])
    steps = {u["call_id"]: u["step"] for u in uses if u["call_id"]}
    return SkillReceipt(
        **{
            k: saved[k]
            for k in (
                "operation_id",
                "action",
                "installation_id",
                "revision",
                "previous_id",
                "asset_id",
                "changed_at",
            )
        },
        uses=uses,
        current_uses=[
            SkillUse.model_validate({**row, "step": steps[str(row["call_id"])]})
            for row in await repo.skill_calls(
                owner, saved["installation_id"], list(steps)
            )
        ]
        if steps
        else [],
    )


async def change(
    svc: Capabilities, owner: str, asset_id: str, body: SkillChange
) -> SkillReceipt:
    repo = svc.repo
    proof = digest([str(asset_id), body.model_dump(mode="json")])
    async with repo.transaction():
        await repo.skill_write_lock(owner)
        prior = await receipt(repo, owner, body.operation_id, proof)
        if prior:
            return prior
        if await repo.skill_import_receipt(owner, body.operation_id):
            raise IdempotencyConflict("Review the original Skill import")
        check, head, rows = await preview(
            svc, owner, asset_id, body.action, body.target, lock=True
        )
        if body.pin != check.pin or body.basis != check.basis:
            raise StaleStateVersion("Review the changed impact before confirming")
        if body.action in ("enable", "switch"):
            for row in rows:
                if body.action == "switch" and row["id"] != str(body.target):
                    continue
                delivery_files(
                    row["detail"]["files"],
                    await repo.skill_package_files(owner, row["id"]),
                )
        if body.action in ("enable", "disable", "remove"):
            status = {
                "enable": "active",
                "disable": "disabled",
                "remove": "disconnected",
            }[body.action]
            changed = await repo.change_skill_status(
                owner, head["installation_id"], head["status"], status
            )
            if changed != {r["id"] for r in rows}:
                raise StaleStateVersion("Review the new Skill versions")
        evidence = check.model_dump(mode="json", include={"uses", "pin", "basis"})
        await repo.decide_skill(
            owner,
            head,
            str(body.target),
            body.operation_id,
            body.action,
            proof,
            evidence,
        )
        saved = await receipt(repo, owner, body.operation_id, proof)
        if saved is None:
            raise NotFound("Skill decision receipt not found")
        return saved
