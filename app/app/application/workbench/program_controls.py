"""Version controls for the shared program detail. Never dispatch as a side effect."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Literal, get_args
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore, WorkbenchStores
from app.application.workbench.program_environment_requests import pinned_image
from app.application.workbench.program_references import (
    check_owner,
    program_pin,
    references,
)
from app.application.workbench.script_usage import meter_matches
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.formal_method_admission_generated import ProgramDraftInventory
from app.domain.workbench.program_controls import (
    RESULT,
    Action,
    DeletionBlock,
    OwnerImpact,
    ProgramChange,
    ProgramControl,
    ProgramControlRecord,
    ProgramImpact,
    ProgramReceipt,
    ProgramTarget,
    ProgramUses,
)
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ScriptEnvironment,
    program_baseline,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


log = logging.getLogger(__name__)
Inventory = Callable[[ProgramTarget], Awaitable[ProgramDraftInventory | None]]


def _receipt(row: dict[str, Any] | None) -> ProgramReceipt:
    if not row:
        raise NotFound("Program decision not found")
    return ProgramReceipt(
        **{
            key: row[key]
            for key in ProgramReceipt.model_fields
            if key not in ("state", "impact")
        },
        impact=OwnerImpact.model_validate({"uses": None, **row["impact"]})
        if row["impact"]
        else None,
        state="deleted"
        if row["erased_at"]
        else "disabled"
        if row["remains_disabled"]
        else RESULT[row["action"]],
    )


async def receipt(
    repo: WorkbenchStore, owner: str, operation: UUID, *, seen: bool = False
) -> ProgramReceipt:
    async with repo.transaction():
        result = _receipt(await repo.program_receipt(owner, operation))
        if seen:
            await repo.acknowledge_program(owner, result)
        return result


def program_impact(facts: dict[str, tuple[int, str | None]]) -> ProgramImpact:
    # The formal source contract accepts delivery terms only for Skills. A
    # frozen program reference alone confers no post-withdrawal execution right.
    counts = {
        key: facts[key][0] if key in facts else 0
        for key in ("frozen", "tasks", "calls", "unsettled", "requests")
    }
    return ProgramImpact(**counts, guaranteed=0, unverified="unverified" in facts)


async def _owner_impact(
    repo: WorkbenchStore,
    owner: str,
    target: ProgramTarget,
    row: ProgramControlRecord,
    facts: dict[str, tuple[int, str | None]],
    inventory: ProgramDraftInventory | None,
) -> tuple[OwnerImpact, list[object], bool]:
    # Count distinct method revisions and distinct sessions. Listing every path
    # through the graph must not multiply the displayed impact.
    items = []
    ref_stamp = None
    presets = None
    if row.program_contract:
        items, presets, ref_stamp = await references(
            repo, owner, program_pin(row, target)
        )
    discovery: set[Literal["chat", "work"]] = {
        kind for item in items for kind in item.defaults
    }
    uses = ProgramUses(
        workshop=inventory.total if inventory else None,
        drafts=facts.get("drafts", (0,))[0],
        trials=facts.get("trials", (0,))[0],
        retention=facts.get("retention", (0,))[0],
        skill_editions=facts.get("skill_editions", (0,))[0],
        experts=len({(i.id, i.version) for i in items if i.kind == "expert"})
        if ref_stamp
        else None,
        sessions=len({i.id for i in items if i.kind == "session"})
        if ref_stamp
        else None,
        discovery=tuple(sorted(discovery)),
        presets=presets,
        registration=(
            "withdrawn"
            if row.withdrawn_at
            else "disabled"
            if row.state == "disabled"
            else "active"
            if row.program_contract and row.verified
            else "unavailable"
        ),
    )
    impact = OwnerImpact(**program_impact(facts).model_dump(), uses=uses)
    evidence: list[object] = [
        ref_stamp,
        inventory.fingerprint if inventory else None,
        uses.model_dump(mode="json"),
    ]
    return impact, evidence, bool(presets) or any(item.program_scope for item in items)


async def review_version(
    repo: WorkbenchStore,
    owner: str,
    target: ProgramTarget,
    *,
    lock: bool = False,
    inventory: ProgramDraftInventory | None = None,
) -> tuple[ProgramControl, ProgramControlRecord]:
    row = await repo.program_control(owner, target, lock=lock)
    facts = await repo.program_impact(owner, target)
    revision = row.control_revision
    latest = (
        await repo.latest_program_receipt(owner, target, revision) if revision else None
    )
    state = row.state
    allowed: list[Action] = []
    if state == "active":
        allowed = ["disable", "withdraw"]
    elif state == "disabled":
        if not row.owner_disabled_at:
            allowed.append("disable")
        elif (
            not row.suspended_at
            and not row.environment_suspended_at
            and row.verified
            and row.program_contract
        ):
            allowed.append("resume")
        allowed.append("withdraw")
    blocks = [key for key in get_args(DeletionBlock) if key in facts]
    if not row.deletion_id:
        if inventory is None and "unverified" not in blocks:
            blocks.append("unverified")
        elif inventory and inventory.total:
            blocks.append("workshop")
    if state != "deleted" and not row.verified and "unverified" not in blocks:
        blocks.append("unverified")
    impact, evidence, selected = await _owner_impact(
        repo, owner, target, row, facts, inventory
    )
    if selected and not row.deletion_id:
        blocks.append("program_choices")
    if not blocks and state != "deleted":
        async with aclosing(repo.deletion_meters(owner, target)) as meters:
            async for meter in meters:
                if not meter_matches(meter):
                    blocks.append("unverified")
                    break
    if not blocks and not row.deletion_id:
        allowed.append("delete")
    target_data = target.model_dump(mode="json")
    view = ProgramControl(
        **target_data,
        revision=revision,
        state=state,
        suspended=row.suspended_at is not None,
        environment_suspended=row.environment_suspended_at is not None,
        allowed=allowed,
        deletion_blocks=blocks,
        latest=_receipt(latest) if latest else None,
        unread=bool(latest and latest["unread"]),
        impact=impact,
        impact_digest=digest(
            [str(owner), target_data, revision, state, allowed, blocks, facts, evidence]
        ),
    )
    return view, row


async def preview(
    repo: WorkbenchStore, owner: str, target: ProgramTarget, *, workshop: Inventory
) -> ProgramControl:
    await check_owner(repo, owner, target)
    inventory = await workshop(target)
    async with repo.transaction():
        view, _ = await review_version(repo, owner, target, inventory=inventory)
        return view


def _check(view: ProgramControl, command: ProgramChange) -> None:
    if (
        view.revision != command.revision
        or command.action not in view.allowed
        or view.impact_digest != command.impact_digest
    ):
        raise StaleStateVersion("Review the current status and affected uses")


async def _resume_image(
    svc: Capabilities, owner: str, target: ProgramTarget, row: ProgramControlRecord
) -> ProgramImage | ScriptEnvironment:
    source = RegisteredSource.model_validate(
        {
            **target.model_dump(),
            "kind": "script",
            "name": row.name,
            "program_contract": row.program_contract,
        }
    )
    try:
        return await pinned_image(svc, owner, owner, source) or program_baseline()
    except CapabilityError as exc:
        # This is a definitive refusal before any decision or dispatch.
        raise StaleStateVersion(
            "Review the selected program environment and access"
        ) from exc


async def change(
    svc: Capabilities, owner: str, command: ProgramChange, *, workshop: Inventory
) -> ProgramReceipt:
    repo = svc.repo
    proof = digest(command.model_dump(mode="json"))
    target = ProgramTarget(
        **{k: getattr(command, k) for k in ProgramTarget.model_fields}
    )

    async def prior(*, lock: bool = False) -> ProgramReceipt | None:
        saved = await repo.program_receipt(owner, command.operation_id, lock=lock)
        if saved and saved["command_digest"] != proof:
            raise IdempotencyConflict("This operation belongs to another decision")
        return _receipt(saved) if saved else None

    # A repeated operation reads the saved receipt even if the workshop is down.
    # Keep token exchange and the workshop read outside any version locks.
    async with repo.transaction():
        if saved := await prior():
            return saved
        await repo.program_control(owner, target)
    inventory = await workshop(target)
    image = None
    if command.action == "resume":
        async with repo.transaction():
            if saved := await prior():
                return saved
            view, row = await review_version(repo, owner, target, inventory=inventory)
            _check(view, command)
            image = await _resume_image(svc, owner, target, row)
        if not svc.script_executor or not await svc.script_executor.offers(image):
            raise StaleStateVersion("The selected execution environment is unavailable")

    async with repo.transaction():
        if saved := await prior(lock=True):
            return saved
        await repo.lock_direct_source(owner, target.source_id)
        if command.action == "withdraw":
            await repo.lock_program_environment_request(owner, target)
        view, row = await review_version(
            repo, owner, target, lock=True, inventory=inventory
        )
        _check(view, command)
        if image and image != await _resume_image(svc, owner, target, row):
            raise StaleStateVersion("The selected execution environment changed")
        await repo.change_program(
            owner, command, proof, view.impact, image.fingerprint() if image else None
        )
        return _receipt(await repo.program_receipt(owner, command.operation_id))


async def clean_programs(stores: WorkbenchStores) -> None:
    """Continue only previously accepted decisions, without loading source text."""
    async with stores() as repo, repo.transaction():
        pending = await repo.claim_program_deletions()
    for item in pending:
        try:
            owner = str(item["owner_actor_id"])
            target = ProgramTarget(
                source_id=item["source_id"],
                version=item["version"],
                digest=item["digest"],
            )
            async with stores() as repo, repo.transaction():
                await repo.lock_direct_source(owner, target.source_id)
                view, row = await review_version(repo, owner, target, lock=True)
                receipt = view.latest
                if (
                    view.state == "deleting"
                    and not view.deletion_blocks
                    and receipt
                    and receipt.action == "delete"
                    and receipt.operation_id == row.deletion_id == item["deletion_id"]
                ):
                    await repo.erase_program(owner, receipt)
        except Exception:
            log.exception("Could not finish program deletion %s", item["deletion_id"])
