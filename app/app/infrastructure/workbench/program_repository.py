"""KnowBench-owned program versions and private environment applications."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.program_controls import recommendation_basis
from app.domain.workbench.registry_sources import (
    PlatformPublication,
    ProgramEnvironment,
    ProgramEnvironmentRequestCommand,
    RegisteredSource,
)
from app.infrastructure.workbench.environment_restrictions import (
    EnvironmentRestrictions,
)
from app.infrastructure.workbench.program_controls import PROGRAM_STATE, ProgramControls
from app.infrastructure.workbench.program_drafts import ProgramDrafts
from app.infrastructure.workbench.program_inbox import ProgramInbox
from app.infrastructure.workbench.program_proposals import ProgramProposals
from app.infrastructure.workbench.program_recommendations import (
    LATEST_CHOICE,
    RECOMMENDED,
    VALID_CONTENT,
    ProgramRecommendations,
)
from app.infrastructure.workbench.program_references import ProgramReferenceRepository
from app.infrastructure.workbench.program_selections import ProgramSelections
from app.infrastructure.workbench.program_trials import ProgramTrials

_EXACT_REVISION = """
    s.owner_actor_id=:owner AND s.source_id=:source_id
    AND s.version=:version AND s.digest=:source_digest
"""

# Read only the owner's receipt, never program text or internal setup data.
_RECEIPT = """
    r.id AS request_id, r.source_id, r.source_version AS version,
    r.source_digest AS digest, r.environment, r.state, r.public_reason,
    r.revision, r.submitted_at, r.updated_at
"""


class ProgramRepositoryMixin(
    ProgramDrafts,
    ProgramProposals,
    ProgramTrials,
    ProgramInbox,
    ProgramSelections,
    ProgramControls,
    ProgramRecommendations,
    ProgramReferenceRepository,
    EnvironmentRestrictions,
):
    async def program_options(self, owner):
        return await self._active_programs(owner, with_choice=True)

    async def direct_registrations(self, owner, *, source_ids=None):
        return await self._active_programs(owner, source_ids=source_ids)

    async def _active_programs(self, owner, *, source_ids=None, with_choice=False):
        rows = await self.session.execute(
            text(f"""
            SELECT source_id,version,kind,name,digest,program_contract
                {f", {RECOMMENDED} AS recommended" if with_choice else ""}
            FROM workbench_registry_sources s {LATEST_CHOICE if with_choice else ""}
            WHERE owner_actor_id=:owner AND kind='script' AND program_contract IS NOT NULL
              AND withdrawn_at IS NULL AND disabled_at IS NULL
              AND (CAST(:ids AS uuid[]) IS NULL OR source_id=ANY(CAST(:ids AS uuid[])))
              AND {VALID_CONTENT}
            ORDER BY name, source_id, version DESC
        """),
            {"owner": owner, "ids": source_ids},
        )
        return rows.mappings().all()

    async def program_versions(self, owner, source_id, revision):
        rows = (
            (
                await self.session.execute(
                    text(f"""
            SELECT s.source_id,s.version,s.kind,s.name,s.digest,s.program_contract,
                   {PROGRAM_STATE} AS state, s.control_revision,
                   coalesce(choice.generation,0) AS generation,
                   {RECOMMENDED} AS recommended,
                   EXISTS(SELECT FROM workbench_program_changes c
                         JOIN workbench_program_notices n USING(owner_actor_id,operation_id)
                         WHERE c.owner_actor_id=s.owner_actor_id AND c.source_id=s.source_id
                           AND c.version=s.version AND n.seen_at IS NULL) AS unread
            FROM workbench_registry_sources s {LATEST_CHOICE}
            WHERE s.owner_actor_id=:owner AND s.kind='script' AND s.source_id=:sid
            ORDER BY s.version DESC"""),
                    {"owner": owner, "sid": source_id},
                )
            )
            .mappings()
            .all()
        )
        if not rows:
            raise NotFound("Program not found")
        if rows[0]["version"] != revision:
            raise StaleStateVersion("Program changed. Reload the resource page.")
        return [
            {
                **{
                    k: v
                    for k, v in row.items()
                    if k not in {"control_revision", "generation"}
                },
                "recommendation_basis": recommendation_basis(
                    owner, row, revision, row.control_revision, row.generation
                )
                if row.state == "active" and row.program_contract
                else None,
                "access": "owner",
            }
            for row in rows
        ]

    async def source_metadata(self, owner, source_id, version, source_digest):
        """Check the pinned bytes in storage without returning private source code."""
        result = await self.session.execute(
            text(f"""
                SELECT source_id, version, kind, name, digest, program_contract,
                       {VALID_CONTENT} AS verified
                FROM workbench_registry_sources s WHERE {_EXACT_REVISION} AND s.disabled_at IS NULL AND s.withdrawn_at IS NULL FOR SHARE OF s
            """),
            dict(
                owner=owner,
                source_id=source_id,
                version=version,
                source_digest=source_digest,
            ),
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise NotFound("Registered source revision not found")
        if not row["verified"]:
            raise CapabilityError(
                "Registered source content differs from its pinned digest"
            )
        return RegisteredSource.model_validate(
            {k: row[k] for k in RegisteredSource.model_fields}
        )

    async def direct_revision(
        self, owner, source_id, version, digest, *, management=False
    ):
        row = (
            (
                await self.session.execute(
                    text("""
            SELECT source_id,version,kind,name,digest,content,program_contract FROM workbench_registry_sources
            WHERE owner_actor_id=:owner AND source_id=:id AND version=:version AND digest=:digest AND deletion_id IS NULL
              AND (:management OR (withdrawn_at IS NULL AND disabled_at IS NULL)) FOR SHARE
        """),
                    {
                        "owner": owner,
                        "id": source_id,
                        "version": version,
                        "digest": digest,
                        "management": management,
                    },
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFound("Registered source revision not found")
        return dict(row)

    async def lock_direct_source(self, owner, source_id):
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 71))"),
            {"key": f"{owner}:{source_id}"},
        )

    async def register_direct_revision(self, owner, source_id, version, draft):
        if not owner:
            raise ValueError("A private program requires a named owner")
        result = await self._register(owner, source_id, version, draft, None)
        await self.index_program(owner, result)
        return result

    async def register_platform_revision(
        self, publication: PlatformPublication, reviewed_release: str
    ):
        """Internal publication from reviewed release material. No user actor or grant."""
        metadata = publication.metadata()
        if reviewed_release != metadata.release_digest():
            raise StaleStateVersion("Program changed after release review")
        if not publication.draft.program_contract.environment.is_baseline():
            raise CapabilityError(
                "Platform publication requires the verified baseline environment"
            )
        return await self._register(
            None,
            metadata.source_id,
            metadata.version,
            publication.draft,
            reviewed_release,
        )

    async def _register(self, owner, source_id, version, draft, release):
        # Only the originating operation may replay its receipt. This writer
        # always appends a new immutable revision, including after withdrawal.
        await self.lock_direct_source(owner, source_id)
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 165))"),
            {"key": str(source_id)},
        )
        if await self.session.scalar(
            text("""SELECT EXISTS(SELECT FROM workbench_registry_sources
                 WHERE source_id=:sid AND (owner_actor_id IS NULL)<>:platform)"""),
            {"sid": source_id, "platform": owner is None},
        ):
            raise IdempotencyConflict("This program ID belongs to another publisher")
        params = {
            "owner": owner,
            "id": source_id,
            "version": version,
            "name": draft.name,
            "kind": draft.kind,
            "content": draft.content,
            "digest": draft.content_digest(),
            "program_contract_json": draft.program_contract.model_dump_json(),
            "release": release,
        }
        previous = (
            (
                await self.session.execute(
                    text("""
                    SELECT version,kind FROM workbench_registry_sources
                    WHERE owner_actor_id IS NOT DISTINCT FROM :owner AND source_id=:id
                    ORDER BY version DESC LIMIT 1
                """),
                    params,
                )
            )
            .mappings()
            .first()
        )
        expected = previous["version"] + 1 if previous else 1
        if version != expected or (previous and previous["kind"] != draft.kind):
            raise StaleStateVersion(
                "Expected the next revision of the same registered source"
            )
        return (
            (
                await self.session.execute(
                    text("""
            INSERT INTO workbench_registry_sources(owner_actor_id, source_id, version, kind, name, content, digest, program_contract,platform_release)
            VALUES (:owner,:id,:version,:kind,:name,:content,:digest,CAST(:program_contract_json AS jsonb),:release)
            RETURNING source_id,version,kind,name,digest,program_contract
        """),
                    params,
                )
            )
            .mappings()
            .one()
        )

    async def platform_editions(
        self, pins: Sequence[Mapping[str, str | int]], *, lock: bool = False
    ) -> Sequence[Mapping[str, Any]]:
        """Only reviewed, enabled editions. No source code crosses this boundary."""
        if not pins:
            return []
        rows = await self.session.execute(
            text(f"""
            SELECT s.source_id,s.version,s.kind,s.name,s.digest,s.program_contract,
                   s.platform_release,s.registered_at,s.control_revision
              FROM workbench_registry_sources s JOIN
                jsonb_to_recordset(CAST(:pins AS jsonb))
                AS p(id uuid, v integer, sha text, release text)
                ON s.source_id=p.id AND s.version=p.v AND s.digest=p.sha
                   AND s.platform_release=p.release
             WHERE s.owner_actor_id IS NULL AND s.kind='script' AND s.withdrawn_at IS NULL
               AND s.disabled_at IS NULL AND s.deletion_id IS NULL AND {VALID_CONTENT}
             ORDER BY s.source_id,s.version DESC
             {"FOR SHARE OF s" if lock else ""}
            """),
            {"pins": json.dumps(pins)},
        )
        return [dict(row) for row in rows.mappings()]

    async def platform_revision(self, source, release):
        row = (
            (
                await self.session.execute(
                    text("""SELECT source_id,version,kind,name,digest,program_contract,content
                FROM workbench_registry_sources
                WHERE owner_actor_id IS NULL AND platform_release=:release AND source_id=:sid
                  AND version=:v AND digest=:sha AND disabled_at IS NULL
                  AND withdrawn_at IS NULL AND deletion_id IS NULL FOR SHARE"""),
                    dict(
                        sid=source.source_id,
                        v=source.version,
                        sha=source.digest,
                        release=release,
                    ),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            raise NotFound("Platform program unavailable")
        return dict(row)

    async def program_environment(
        self, owner, source_id, version, source_digest, *, for_submission=False
    ):
        # Only a submission needs to serialize with withdrawal. Keep source bytes
        # in PostgreSQL even when validating the digest of the saved revision.
        sql = f"""
            SELECT s.program_contract->'environment' AS required,
                   s.withdrawn_at IS NULL AND s.disabled_at IS NULL AS active, {_RECEIPT}
            FROM workbench_registry_sources s
            LEFT JOIN workbench_program_environment_requests r
              ON r.owner_actor_id=s.owner_actor_id AND r.source_id=s.source_id
             AND r.source_version=s.version AND r.source_digest=s.digest
            WHERE {_EXACT_REVISION} AND (s.erased_at IS NOT NULL OR {VALID_CONTENT})
              AND s.kind='script'
              AND s.program_contract IS NOT NULL
        """
        if for_submission:
            sql += (
                " AND s.disabled_at IS NULL AND s.withdrawn_at IS NULL FOR SHARE OF s"
            )
        result = await self.session.execute(
            text(sql),
            dict(
                owner=owner,
                source_id=source_id,
                version=version,
                source_digest=source_digest,
            ),
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise NotFound("Registered program revision not found")
        request = dict(row)
        active = request.pop("active")
        required = ProgramEnvironment.model_validate(request.pop("required"))
        if request["request_id"] is None:
            return required, None, active
        if request["environment"] != required.model_dump(mode="json"):
            raise StaleStateVersion("Stored request does not match this program")
        return required, request, active

    async def submit_program_environment_request(
        self,
        owner,
        command: ProgramEnvironmentRequestCommand,
        required: ProgramEnvironment,
    ):
        operation_id = command.operation_id
        source_id = command.source_id
        version = command.version
        source_digest = command.digest
        environment_value = required.model_dump(mode="json")
        request_digest = digest(
            [
                "program-environment-request",
                str(source_id),
                version,
                source_digest,
                environment_value,
            ]
        )
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 134))"),
            {"key": f"{owner}:program-environment-request:{operation_id}"},
        )
        previous = await self.session.execute(
            text(f"""
                SELECT o.request_digest,{_RECEIPT}
                FROM workbench_program_environment_request_operations o
                JOIN workbench_program_environment_requests r
                  ON r.id=o.request_id AND r.owner_actor_id=o.owner_actor_id
                WHERE o.owner_actor_id=:owner AND o.operation_id=:operation_id
            """),
            {"owner": owner, "operation_id": operation_id},
        )
        operation = previous.mappings().one_or_none()
        if operation is not None:
            receipt = dict(operation)
            if receipt.pop("request_digest") != request_digest:
                raise IdempotencyConflict(
                    "This operation belongs to a different program request"
                )
            return receipt

        # Distinct operations for the same revision converge via the unique
        # constraint. Do not update the original request or its timestamps.
        inserted = await self.session.execute(
            text(f"""
                INSERT INTO workbench_program_environment_requests AS r(
                    owner_actor_id,source_id,source_version,source_digest,environment
                ) VALUES (:owner,:source_id,:version,:source_digest,CAST(:environment AS jsonb))
                ON CONFLICT (owner_actor_id,source_id,source_version,source_digest)
                    DO NOTHING
                RETURNING {_RECEIPT}
            """),
            dict(
                owner=owner,
                source_id=source_id,
                version=version,
                source_digest=source_digest,
                environment=json.dumps(environment_value, separators=(",", ":")),
            ),
        )
        request = inserted.mappings().one_or_none()
        if request is None:
            _, request, _ = await self.program_environment(
                owner, source_id, version, source_digest
            )
        if request is None:
            raise RuntimeError("Environment request was not persisted")
        await self.session.execute(
            text("""
                INSERT INTO workbench_program_environment_request_operations(
                    owner_actor_id,operation_id,request_id,request_digest
                ) VALUES (:owner,:operation_id,:request_id,:request_digest)
            """),
            {
                "owner": owner,
                "operation_id": operation_id,
                "request_id": request["request_id"],
                "request_digest": request_digest,
            },
        )
        return dict(request)
