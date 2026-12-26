"""Submit or recheck a preparation request for a fixed program environment."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import UUID

from app.application.ports.programs import EnvironmentEvidence
from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.environment_checks import EnvironmentAccess, verified_image
from app.domain.workbench.errors import Forbidden, NotFound, StaleStateVersion
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.registry_sources import (
    EnvironmentChoice,
    ProgramEnvironment,
    ProgramEnvironmentRequestCommand,
    RegisteredSource,
    SelectEnvironment,
)
from app.domain.workbench.script_contract_generated import ProgramImage

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class EnvironmentStatus(TypedDict):
    supported: bool
    request: dict[str, Any] | None
    choice: EnvironmentChoice | None


def environment_access(
    grants: Sequence[EnvironmentAccess],
    actor: str | UUID,
    row: EnvironmentEvidence,
    image: ProgramImage,
) -> EnvironmentAccess | None:
    if row.state != "ready" or row.revision != row.verified_revision:
        return None
    fingerprint = image.fingerprint()
    if row.selected_version is not None and row.fingerprint != fingerprint:
        return None
    return next(
        (grant for grant in grants if grant.active(actor, fingerprint)),
        None,
    )


async def selected_image(
    repo: WorkbenchStore,
    grants: Sequence[EnvironmentAccess],
    actor: str | UUID,
    owner: str | UUID,
    source: RegisteredSource | ProgramTarget,
    environment: ProgramEnvironment,
    *,
    lock: bool,
) -> ProgramImage | None:
    """Look up the exact approved image for the original actor and source version."""
    row = await repo.accepted_environment(
        owner, source.source_id, source.version, selected=True, lock=lock
    )
    image = verified_image(row)
    if (
        row is None
        or not image
        or row.original_digest != source.digest
        or row.environment != environment.model_dump(mode="json")
        or not environment_access(grants, actor, row, image)
    ):
        return None
    return image


async def pinned_image(
    svc: Capabilities, actor: str | UUID, owner: str, source: RegisteredSource
) -> ProgramImage | None:
    """Resolve a binding at dispatch time. Source and execution rights are separate."""
    contract = source.program_contract
    if source.kind != "script" or contract is None:
        raise CapabilityError("This archived program has no executable contract")
    if contract.environment.is_baseline():
        return None
    image = await selected_image(
        svc.repo,
        svc.program_access,
        actor,
        owner,
        source,
        contract.environment,
        lock=True,
    )
    if not image:
        raise CapabilityError("The requested program environment is unavailable")
    return image


async def submit(
    svc: Capabilities, owner: str, command: ProgramEnvironmentRequestCommand
) -> Mapping[str, Any]:
    async with svc.repo.transaction():
        required, _, _ = await svc.repo.program_environment(
            owner,
            command.source_id,
            command.version,
            command.digest,
            for_submission=True,
        )
        if required.is_baseline():
            raise CapabilityError("This program already uses the available environment")
        if await svc.repo.accepted_environment(
            owner, command.source_id, command.version, selected=True
        ):
            raise StaleStateVersion("This program already has a selected environment")
        return await svc.repo.submit_program_environment_request(
            owner, command, required
        )


async def get_for_revision(
    svc: Capabilities, owner: str, source_id: UUID, version: int, source_digest: str
) -> EnvironmentStatus:
    required, request, active = await svc.repo.program_environment(
        owner, source_id, version, source_digest
    )
    supported = active and required.is_baseline()
    choice = None
    if not supported:
        row = await svc.repo.accepted_environment(
            owner, source_id, version, selected=request is None
        )
        image = verified_image(row)
        if row and image:
            latest = await svc.repo.compare_program_versions(owner, source_id, version)
            grant = environment_access(svc.program_access, owner, row, image)
            revision = await svc.repo.environment_revision(image.fingerprint())
            suspended = revision % 2 == 1
            available = bool(
                not suspended
                and active
                and grant
                and svc.script_executor
                and await svc.script_executor.offers(image)
                and grant.active(owner, image.fingerprint())
            )
            choice = EnvironmentChoice(
                resolved=ProgramEnvironment.model_validate(
                    image.model_dump(exclude={"image_digest"})
                ),
                fingerprint=image.fingerprint(),
                latest_version=latest["version"],
                latest_digest=latest["digest"],
                changed=latest["changed"],
                selected_version=row.selected_version,
                available=available,
                suspended=suspended,
            )
            supported = available and row.selected_version == version
    return {"supported": supported, "request": request, "choice": choice}


async def select(
    svc: Capabilities, owner: str, cmd: SelectEnvironment
) -> Mapping[str, Any]:
    repo = svc.repo
    proof = digest(cmd.model_dump(mode="json"))
    # Check the provider outside the source lock. It cannot allocate a container.
    async with repo.transaction():
        saved = await repo.selection_receipt(owner, cmd.operation_id, proof)
        if saved:
            return saved
        row = await repo.accepted_environment(owner, cmd.source_id, cmd.version)
        if not row or row.request_id != cmd.request_id:
            raise NotFound("No accepted environment for this revision")
        image = verified_image(row)
        if not image or not environment_access(svc.program_access, owner, row, image):
            raise Forbidden("This environment is not authorized")
        revision = await repo.environment_revision(image.fingerprint())
        if revision % 2:
            raise StaleStateVersion("This environment is suspended")
    if not svc.script_executor or not await svc.script_executor.offers(image):
        raise StaleStateVersion("This environment is not currently offered")
    async with repo.transaction():
        await repo.lock_selection(owner, cmd.operation_id)
        saved = await repo.selection_receipt(owner, cmd.operation_id, proof)
        if saved:
            return saved
        if await repo.environment_revision(image.fingerprint(), lock=True) != revision:
            raise StaleStateVersion("The environment status changed")
        await repo.lock_direct_source(owner, cmd.source_id)
        current = await repo.accepted_environment(
            owner, cmd.source_id, cmd.version, lock=True
        )
        latest = await repo.compare_program_versions(owner, cmd.source_id, cmd.version)
        if (
            not current
            or current.request_id != cmd.request_id
            or current.selected_version is not None
            or current.original_digest != cmd.digest
            or current.revision != cmd.request_revision
            or verified_image(current) != image
            or image.fingerprint() != cmd.fingerprint
            or latest["version"] != cmd.latest_version
            or latest["digest"] != cmd.latest_digest
        ):
            raise StaleStateVersion(
                "Compare the latest program and environment before selecting"
            )
        grant = environment_access(svc.program_access, owner, current, image)
        if not grant:
            raise Forbidden("This environment is not authorized")
        return await repo.save_selection(
            owner, cmd, proof, digest(grant.model_dump(mode="json"))
        )
