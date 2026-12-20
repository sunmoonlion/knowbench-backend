"""Review an installation before changing availability or returning to a retained edition."""

from app.application.workbench.skill_versions import current, edition, pin
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.skill_changes import SkillImpact, SkillReceipt, SkillUse
from app.domain.workbench.skill_impact import frozen_uses
from app.domain.workbench.skill_package import delivery_files


async def preview(svc, owner, asset_id, action, target=None, *, lock=False):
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
    target = str(target or asset_id)
    if (target != str(asset_id)) != (action == "switch") or not any(
        r["id"] == target for r in rows
    ):
        raise CapabilityError("Choose a retained edition from this installation")
    if any(r["status"] != head["status"] for r in rows):
        raise StaleStateVersion("Review the installation state")
    installation = head["installation_id"]
    affected = await repo.skill_references(owner, installation)
    tasks = affected.pop("formal")
    # A call can finish before its step advances. Keep the receipt in that interval.
    calls = await repo.skill_calls(
        owner,
        installation,
        active_attempts=tuple(
            task["active_attempt_id"] for task in tasks if task["active_attempt_id"]
        ),
    )
    affected["uses"].extend(frozen_uses(tasks, rows, calls))
    result = SkillImpact.model_validate(
        dict(pin=pin(head), target=target, action=action, basis="", **affected)
    )
    result.basis = digest(
        [
            str(owner),
            result.model_dump(mode="json"),
            [(edition(r), r["revision"], r["status"]) for r in rows],
        ]
    )
    return result, head, rows


async def receipt(repo, owner, operation, proof=None):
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


async def change(svc, owner, asset_id, body):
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
        return await receipt(repo, owner, body.operation_id, proof)
