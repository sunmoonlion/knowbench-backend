"""Version controls for the shared program detail. Never dispatch as a side effect."""

from app.application.workbench.program_environment_requests import pinned_image
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_controls import (
    RESULT,
    Action,
    ProgramChange,
    ProgramControl,
    ProgramImpact,
    ProgramReceipt,
    ProgramTarget,
)
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.script_contract_generated import program_baseline


def _receipt(row):
    if not row:
        raise NotFound("Program decision not found")
    return ProgramReceipt(
        **{key: row[key] for key in ProgramReceipt.model_fields if key != "state"},
        state="disabled" if row.remains_disabled else RESULT[row.action],
    )


async def receipt(repo, owner, operation, *, seen=False):
    async with repo.transaction():
        result = _receipt(await repo.program_receipt(owner, operation))
        if seen:
            await repo.acknowledge_program(owner, result)
        return result


def program_impact(facts):
    # The formal source contract accepts delivery terms only for Skills. A
    # frozen program reference alone confers no post-withdrawal execution right.
    counts = {
        key: facts[key][0] if key in facts else 0
        for key in ("frozen", "tasks", "calls", "unsettled", "requests")
    }
    return ProgramImpact(**counts, guaranteed=0, unverified="unverified" in facts)


async def review_version(repo, owner, target, *, lock=False):
    row = await repo.program_control(owner, target, lock=lock)
    facts = await repo.program_impact(owner, target)
    revision = row.control_revision
    latest = (
        await repo.latest_program_receipt(owner, target, revision) if revision else None
    )
    state = (
        "withdrawn" if row.withdrawn_at else "disabled" if row.disabled_at else "active"
    )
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
    impact = program_impact(facts)
    target_data = target.model_dump(mode="json")
    view = ProgramControl(
        **target_data,
        revision=revision,
        state=state,
        suspended=row.suspended_at is not None,
        environment_suspended=row.environment_suspended_at is not None,
        allowed=allowed,
        latest=_receipt(latest) if latest else None,
        unread=bool(latest and latest.unread),
        impact=impact,
        impact_digest=digest(
            [str(owner), target_data, revision, state, allowed, facts]
        ),
    )
    return view, row


async def preview(repo, owner, target: ProgramTarget):
    async with repo.transaction():
        view, _ = await review_version(repo, owner, target)
        return view


def _check(view, command):
    if (
        view.revision != command.revision
        or command.action not in view.allowed
        or view.impact_digest != command.impact_digest
    ):
        raise StaleStateVersion("Review the current status and affected uses")


async def _resume_image(svc, owner, target, row):
    source = RegisteredSource(
        **target.model_dump(),
        kind="script",
        name=row.name,
        program_contract=row.program_contract,
    )
    try:
        return await pinned_image(svc, owner, owner, source) or program_baseline()
    except CapabilityError as exc:
        # This is a definitive refusal before any decision or dispatch.
        raise StaleStateVersion(
            "Review the selected program environment and access"
        ) from exc


async def change(svc, owner, command: ProgramChange):
    repo = svc.repo
    proof = digest(command.model_dump(mode="json"))
    target = ProgramTarget(
        **{k: getattr(command, k) for k in ProgramTarget.model_fields}
    )

    async def prior(*, lock=False):
        saved = await repo.program_receipt(owner, command.operation_id, lock=lock)
        if saved and saved.command_digest != proof:
            raise IdempotencyConflict("This operation belongs to another decision")
        return _receipt(saved) if saved else None

    image = None
    if command.action == "resume":
        # No external calls inside the write transaction, even for a retry.
        async with repo.transaction():
            if saved := await prior():
                return saved
            view, row = await review_version(repo, owner, target)
            _check(view, command)
            image = await _resume_image(svc, owner, target, row)
        if not svc.script_executor or not await svc.script_executor.offers(image):
            raise StaleStateVersion("The selected execution environment is unavailable")

    async with repo.transaction():
        if saved := await prior(lock=True):
            return saved
        await repo.lock_direct_source(owner, target.source_id)
        view, row = await review_version(repo, owner, target, lock=True)
        _check(view, command)
        if image and image != await _resume_image(svc, owner, target, row):
            raise StaleStateVersion("The selected execution environment changed")
        await repo.change_program(
            owner, command, proof, view.impact, image.fingerprint() if image else None
        )
        return _receipt(await repo.program_receipt(owner, command.operation_id))
