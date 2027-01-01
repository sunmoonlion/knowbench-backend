"""One inert preview, one selected package and one owner-bound installation."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from pydantic import BaseModel

from app.application.classification_replica import Replica
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import resource_catalog
from app.application.workbench import skill_versions as versions
from app.application.workbench.resource_handoffs import require_open
from app.application.workbench.skill_programs import verify_choices
from app.application.workbench.skill_suggestions import attach_evidence
from app.domain.workbench.capabilities import CapabilityError, digest, public_asset
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.platform_skills import PlatformInput, published
from app.domain.workbench.resource_catalog import Assignment
from app.domain.workbench.skill_installation import (
    TECHNICAL_NAME,
    ArchiveInput,
    RepositoryInput,
    SkillConfirmation,
    SkillPreview,
    WrittenInput,
    candidate,
    repository_packages,
)
from app.domain.workbench.skill_package import instruction_package, unpack_skill
from app.domain.workbench.skill_programs import SkillPrograms

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


def platform_package(
    svc: Capabilities, source: PlatformInput
) -> tuple[dict[str, Any], dict[str, Any]]:
    publication = published(svc.platform_skills, source)
    package = instruction_package(publication.content)
    item = candidate(package)
    item.update(name=publication.offer.name, version=publication.offer.version)
    return item, package


def local_package(source: WrittenInput | ArchiveInput) -> dict[str, Any]:
    if isinstance(source, ArchiveInput):
        return unpack_skill(source.archive_base64)
    return instruction_package(source.content)


class RepositoryUnavailable(CapabilityError):
    code = "skill_repository_unavailable"


async def download(svc: Capabilities, source: RepositoryInput) -> dict[str, Any]:
    if svc.skill_source is None:
        raise CapabilityError("Repository installation is not configured")
    try:
        return await svc.skill_source.fetch(source.url)
    except CapabilityError as exc:
        raise RepositoryUnavailable("The public repository could not be read") from exc


def _active_preview(row: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not row:
        raise NotFound("Skill preview not found")
    if (
        row["expired"]
        or not row["preview"]
        or any(
            "entry" not in dep or "trigger" not in dep
            for candidate in row["preview"]["candidates"]
            for dep in candidate.get("program_requirements", [])
        )
    ):
        raise StaleStateVersion("Review the Skill again")
    return row


def page(
    row: Mapping[str, Any] | None, search: str = "", offset: int = 0
) -> dict[str, Any]:
    row = _active_preview(row)
    data = row["preview"]
    all_items = data["candidates"]
    key = search.strip().casefold()
    items = [
        i
        for i in all_items
        if key in (i["name"] or "").casefold() or key in i["path"].casefold()
    ]
    return dict(
        preview_id=row["preview_id"],
        expires_at=row["expires_at"],
        kind=data["source"]["kind"],
        repository=data.get("repository"),
        commit=data.get("commit"),
        count=len(items),
        total=len(all_items),
        candidates=items[offset : offset + 5],
    )


async def present_page(
    repo: WorkbenchStore,
    owner: str,
    row: Mapping[str, Any] | None,
    search: str = "",
    offset: int = 0,
) -> dict[str, Any]:
    result = page(row, search, offset)
    programs = SkillPrograms(await repo.direct_registrations(owner))
    if result["kind"] != "platform" and programs.options():
        result["program_options"] = programs.options()
    result["candidates"] = [
        {**item, "program_status": programs.matches(item)}
        if item.get("program_requirements")
        else item
        for item in result["candidates"]
    ]
    return result


async def preview(svc: Capabilities, owner: str, body: SkillPreview) -> dict[str, Any]:
    fingerprint = digest(body.model_dump(mode="json"))
    async with svc.repo.transaction():
        row = await svc.repo.skill_import(owner, body.preview_id)
        if row:
            if row["source_digest"] != fingerprint:
                raise IdempotencyConflict("Skill preview changed or cancelled")
            return await present_page(svc.repo, owner, row)
    source = body.source
    data: dict[str, Any] = {"source": source.model_dump()}
    if isinstance(source, PlatformInput):
        item, _ = platform_package(svc, source)
        data["candidates"] = [item]
    elif isinstance(source, RepositoryInput):
        result = await download(svc, source)
        packages = await asyncio.to_thread(
            repository_packages,
            result["archive"],
            result["prefix"],
            commit=result["commit"],
        )
        if not packages:
            raise CapabilityError("No SKILL.md in the selected repository directory")
        data.update(
            repository=result["repository"],
            commit=result["commit"],
            candidates=[entry for entry, _ in packages],
        )
    else:
        item = await asyncio.to_thread(lambda: candidate(local_package(source)))
        data["candidates"] = [item]
    async with svc.repo.transaction():
        await versions.compare_import(svc.repo, owner, body.update, data)
        return await present_page(
            svc.repo,
            owner,
            await svc.repo.stage_skill_import(
                owner, body.preview_id, fingerprint, data
            ),
        )


def _result(
    asset: dict, operation: UUID, assigned: Assignment | None
) -> dict[str, Any]:
    return public_asset(asset) | dict(
        operation_id=str(operation),
        classification=assigned.model_dump(mode="json") if assigned else None,
    )


async def receipt(
    svc: Capabilities, owner: str, operation_id: UUID, confirmation: str | None = None
) -> dict[str, Any] | None:
    saved = await svc.repo.skill_import_receipt(owner, operation_id)
    if saved:
        if confirmation is not None and confirmation != saved["confirmation_digest"]:
            raise IdempotencyConflict("Review the original Skill import")
        asset = await svc.repo.capability_asset(owner, str(saved["asset_id"]))
        assigned = (
            Assignment.model_validate({k: saved[k] for k in Assignment.model_fields})
            if saved["operation"]
            else None
        )
        return _result(asset, operation_id, assigned)
    if confirmation is None:
        raise NotFound("Skill import receipt not found")
    return None


async def materialize(
    svc: Capabilities, preview_id: UUID, data: dict[str, Any], selected: dict[str, Any]
) -> dict[str, Any]:
    source = SkillPreview.model_validate(
        dict(preview_id=preview_id, source=data["source"])
    ).source
    if isinstance(source, PlatformInput):
        item, package = platform_package(svc, source)
        if item != selected:
            raise StaleStateVersion("Review the current platform Skill")
        return package
    if isinstance(source, RepositoryInput):
        # Resolve the user's link again. An updated branch must not silently replace
        # the preview. GitHubSkills always downloads by the resolved immutable SHA.
        result = await download(svc, source)
        if (
            result["repository"] != data["repository"]
            or result["commit"] != data["commit"]
        ):
            raise StaleStateVersion("The source revision changed")
        packages = await asyncio.to_thread(
            repository_packages,
            result["archive"],
            result["prefix"],
            commit=data["commit"],
            only=selected["path"],
        )
        if len(packages) != 1 or packages[0][0] != selected:
            raise StaleStateVersion("Review the changed repository package")
        return await asyncio.to_thread(unpack_skill, packages[0][1])
    package = await asyncio.to_thread(local_package, source)
    if candidate(package) != selected:
        raise StaleStateVersion("Review the changed Skill package")
    return package


def _requirements(
    items: Sequence[BaseModel], declared: list[dict[str, Any]], *, platform: bool
) -> list[dict[str, Any]]:
    confirmed = [r.model_dump(mode="json") for r in items]
    if not all(r in confirmed for r in declared):
        raise StaleStateVersion("Review the declared dependencies")
    if platform and confirmed != declared:
        raise StaleStateVersion("Review the published dependencies")
    if any(not r.get("purpose") for r in confirmed if r not in declared):
        raise CapabilityError("Describe when each additional operation is needed")
    return [
        {**r, "origin": "declared" if r in declared else "confirmed"} for r in confirmed
    ]


def selected_skill(
    data: dict[str, Any], body: SkillConfirmation
) -> tuple[dict[str, Any], dict[str, Any]]:
    item = next((i for i in data["candidates"] if i["path"] == body.path), None)
    if not item or data["source"]["kind"] != body.kind or body.digest != item["digest"]:
        raise StaleStateVersion("Review the selected source and package")
    if item["nested"]:
        raise CapabilityError("Select a directory without nested Skills")
    fields = {}
    for key in ("name", "description", "version"):
        value = item[key]
        supplied = getattr(body, key)
        if key == "version" and data.get("commit"):
            value = value or data["commit"]
        if value and supplied is not None or not value and not supplied:
            raise StaleStateVersion("Fill only missing Skill metadata")
        fields[key] = value if supplied is None else supplied.strip()
    platform = body.kind == "platform"
    fields["tool_requirements"] = _requirements(
        body.tool_requirements, item["requirements"], platform=platform
    )
    programs = _requirements(
        body.program_requirements,
        item.get("program_requirements", []),
        platform=platform,
    )
    if programs:
        fields["program_requirements"] = programs
    fields["imported_from"] = body.kind
    if platform:
        fields["platform"] = PlatformInput.model_validate(data["source"]).identity()
    if body.kind == "repository":
        fields["source"] = dict(
            repository=data["repository"], commit=data["commit"], path=item["path"]
        )
    return item, fields


async def install(
    svc: Capabilities,
    owner: str,
    preview_id: UUID,
    body: SkillConfirmation,
    *,
    handoff: UUID | None = None,
    replica: Replica | None = None,
) -> dict[str, Any]:
    proof = digest(
        dict(
            preview=str(preview_id),
            handoff=str(handoff) if handoff else None,
            confirmation=body.model_dump(mode="json"),
        )
    )
    async with svc.repo.transaction():
        row = await svc.repo.skill_import(owner, preview_id)
        previous = await receipt(svc, owner, body.operation_id, proof)
        if previous:
            return previous
        data = _active_preview(row)["preview"]
        item, fields = selected_skill(data, body)
    material = await materialize(
        svc, preview_id, data, {k: v for k, v in item.items() if k != "comparison"}
    )
    resources = material.pop("resources")
    material.pop("content", None)
    label = fields.pop("name")
    name = (
        fields["platform"]["slug"]
        if body.kind == "platform"
        else (
            label if TECHNICAL_NAME.fullmatch(label) else "skill-" + item["digest"][:24]
        )
    )
    async with svc.repo.transaction():
        current = await svc.repo.skill_import(owner, preview_id, lock=True)
        previous = await receipt(svc, owner, body.operation_id, proof)
        if previous:
            return previous
        if body.classification and await svc.repo.resource_specialty_receipt(
            owner, body.operation_id, proof
        ):
            raise IdempotencyConflict("Review the original classification")
        if await svc.repo.skill_decision(owner, body.operation_id):
            raise IdempotencyConflict("Review the original Skill decision")
        if _active_preview(current)["preview"] != data:
            raise StaleStateVersion("Review the new Skill preview")
        await require_open(svc, owner, handoff, "skill")
        await attach_evidence(svc.repo, owner, preview_id, body, fields)
        await verify_choices(svc.repo, owner, fields)
        head, rows = await versions.change_target(svc.repo, owner, data, item, body)
        if head and handoff is not None:
            raise StaleStateVersion("Switch the version separately before choosing it")
        fields["digest"] = item["digest"]
        if not head and body.kind in ("repository", "platform"):
            other = versions.same_source(
                await svc.repo.skill_editions(owner), data, item["path"]
            )
            if other:
                rows = [other]
                if versions.changed_release(other, data):
                    raise StaleStateVersion("Review the new version before switching")
        existing = versions.identical_version(rows, fields, label)
        if existing:
            asset = await svc.repo.capability_asset(owner, existing["id"], lock=True)
        else:
            asset = await svc.repo.capability_insert(
                dict(
                    id=str(uuid4()),
                    owner_actor_id=owner,
                    kind="skill",
                    name=name,
                    status="active",
                    request_id="skill-import:" + str(body.operation_id),
                    request_digest=proof,
                    detail=material | fields | dict(display_name=label),
                ),
                resources=resources,
            )
            await svc.repo.register_skill_version(
                owner,
                asset["id"],
                head["installation_id"] if head else None,
                data["source"].get("url"),
            )
        if head and asset["id"] != head["id"]:
            await svc.repo.decide_skill(
                owner,
                head,
                asset["id"],
                body.operation_id,
                "switch",
                proof,
                item["comparison"]["switch"],
            )
        assigned = None
        if body.classification:
            asset_id = UUID(str(asset["id"]))
            units = await resource_catalog.source_units(svc, owner, "skill", asset_id)
            unit = units.get(asset["revision"], {}).get("skill")
            if not unit:
                raise StaleStateVersion("Check the active Skill version")
            saved = await resource_catalog.initial_choice(
                svc,
                owner,
                unit,
                "skill",
                asset_id,
                body.operation_id,
                body.classification,
                proof,
                await resource_catalog.current_catalog(replica),
            )
            assigned = saved.classification
        await svc.repo.finish_skill_import(
            owner, preview_id, body.operation_id, proof, asset["id"]
        )
        if handoff is not None:
            if asset["status"] != "active":
                raise StaleStateVersion("Review the disabled Skill before choosing it")
            await svc.repo.advance_handoff(owner, handoff, "open", "completed", asset)
        return _result(asset, body.operation_id, assigned)
