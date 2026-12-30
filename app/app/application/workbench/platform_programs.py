"""Resolve an operator's decision against a real, enabled registry release."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.program_controls import PlatformAccess, ProgramListing
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.source_licenses import SourceLicense

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.formal_methods import FormalMethods


@dataclass(frozen=True)
class Edition:
    source: RegisteredSource
    license: SourceLicense
    epoch: int
    registered_at: datetime

    def listing(self) -> ProgramListing:
        rights = self.license.program
        assert rights
        info = self.source.model_dump()
        contract = self.source.program_contract
        assert contract
        key = None
        if contract.alternatives:
            key = self.license.source.entry
            info["program_contract"] = contract.model_copy(
                update={"entrypoint": contract.resolve_entry(key), "alternatives": ()}
            )
        return ProgramListing(
            **info,
            access=PlatformAccess(
                entry_key=key,
                reference=rights.reference,
                trial=rights.trial,
                expires_at=self.license.expires_at,
            ),
            state="active",
            recommended=False,
            recommendation_basis=None,
            unread=False,
        )


async def published(
    methods: FormalMethods,
    subject: str | None,
    *,
    source_id: str | UUID | None = None,
    version: int | str | None = None,
    lock: bool = False,
) -> dict[tuple[UUID, int], Edition]:
    """Apply the subject, validity and visibility tests before grouping or counting."""
    if not subject:
        return {}
    now = methods.now()
    licenses = {
        (UUID(r.source.source), int(r.source.version)): r
        for r in methods.source_licenses.issued_to(subject)
        if r.program
        and r.program.view
        and r.active(now)
        and (source_id is None or str(source_id) == r.source.source)
        and (version is None or str(version) == r.source.version)
    }
    if not licenses:
        return {}
    pins = [
        dict(
            id=r.source.source,
            v=int(r.source.version),
            sha=r.source.digest,
            release=r.program.release,
        )
        for r in licenses.values()
        if r.program
    ]
    result = {}
    for row in await methods.repo.platform_editions(pins, lock=lock):
        key = (row["source_id"], row["version"])
        record = licenses[key]
        source = RegisteredSource.model_validate(
            {k: row[k] for k in RegisteredSource.model_fields}
        )
        if (
            not source.program_contract
            or record.source.entry not in source.program_contract.entries()
            or source.release_digest() != row["platform_release"]
            or not record.active(methods.now())
        ):
            continue
        result[key] = Edition(
            source, record, row["control_revision"], row["registered_at"]
        )
    return result


async def versions(
    svc: Capabilities, owner: str, subject: str | None, source_id: UUID, revision: int
) -> list[ProgramListing]:
    rows = await published(svc.formal_sources, subject, source_id=source_id)
    if not rows:
        return [
            ProgramListing.model_validate(row)
            for row in await svc.repo.program_versions(owner, source_id, revision)
        ]
    items = [row.listing() for row in rows.values()]
    if items[0].version != revision:
        raise StaleStateVersion("Reload available program versions")
    return items


async def resolve(
    methods: FormalMethods,
    subject: str | None,
    source_id: str | UUID,
    version: int | str,
    checksum: str,
    *,
    action: Literal["trial", "reference"],
) -> Edition | None:
    choices = await published(
        methods, subject, source_id=source_id, version=version, lock=True
    )
    edition = choices.get((UUID(str(source_id)), int(version)))
    if not edition:
        return None
    rights = edition.license.program
    if (
        not rights
        or edition.source.digest != checksum
        or not (
            (action == "trial" and rights.trial)
            or (action == "reference" and rights.reference)
        )
    ):
        raise NotFound("Program unavailable for this action")
    return edition


async def trial_authority(
    methods: FormalMethods | None, owner: str, row: dict[str, Any], current: str
) -> str:
    """Historical evidence survives withdrawal. Its original permission may not."""
    if not methods or not row["source_id"]:
        return "unknown"
    subject = await methods.repo.subject_of_actor(owner)
    if not subject:
        return "unknown"
    for record in methods.source_licenses.issued_to(subject):
        if (
            record.program is None
            or record.source.source != str(row["source_id"])
            or record.source.version != row["version"]
        ):
            continue
        if (
            record.status == "revoked"
            or not record.program.view
            or not record.program.trial
        ):
            return "withdrawn"
        if record.expires_at <= methods.now():
            return "expired"
        if not record.active(methods.now()) or record.basis != row["platform_basis"]:
            return "changed"
        return current
    return "withdrawn"
