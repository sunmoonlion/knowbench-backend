"""KnowBench-owned program versions and private environment applications."""

import json

from sqlalchemy import text

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.registry_sources import (
    ProgramEnvironment,
    ProgramEnvironmentRequestCommand,
    RegisteredSource,
)
from app.infrastructure.workbench.environment_restrictions import (
    EnvironmentRestrictions,
)
from app.infrastructure.workbench.program_controls import PROGRAM_STATE, ProgramControls
from app.infrastructure.workbench.program_selections import ProgramSelections

_EXACT_REVISION = """
    s.owner_actor_id=:owner AND s.source_id=:source_id
    AND s.version=:version AND s.digest=:source_digest
"""
_VALID_CONTENT = (
    "s.digest='sha256:' || encode(sha256(convert_to(s.content, 'UTF8')), 'hex')"
)

# Read only the owner's receipt, never program text or internal setup data.
_RECEIPT = """
    r.id AS request_id, r.source_id, r.source_version AS version,
    r.source_digest AS digest, r.environment, r.state, r.public_reason,
    r.revision, r.submitted_at, r.updated_at
"""


class ProgramRepositoryMixin(
    ProgramSelections, ProgramControls, EnvironmentRestrictions
):
    async def direct_registrations(self, owner):
        rows = await self.session.execute(
            text("""
            SELECT source_id,version,kind,name,digest,program_contract FROM workbench_registry_sources
            WHERE owner_actor_id=:owner AND kind='script' AND program_contract IS NOT NULL
              AND withdrawn_at IS NULL AND disabled_at IS NULL ORDER BY name, source_id, version DESC
        """),
            {"owner": owner},
        )
        return rows.mappings().all()

    async def program_versions(self, owner, source_id, revision):
        rows = (
            (
                await self.session.execute(
                    text(
                        """
            SELECT source_id,version,kind,name,digest,program_contract,
                   """
                        + PROGRAM_STATE
                        + """ AS state,
                   EXISTS(SELECT FROM workbench_program_changes c
                         JOIN workbench_program_notices n USING(owner_actor_id,operation_id)
                         WHERE c.owner_actor_id=s.owner_actor_id AND c.source_id=s.source_id
                           AND c.version=s.version AND n.seen_at IS NULL) AS unread
            FROM workbench_registry_sources s
            WHERE owner_actor_id=:owner AND kind='script' AND source_id=:sid
            ORDER BY version DESC"""
                    ),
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
        return rows

    async def source_metadata(self, owner, source_id, version, source_digest):
        """Check the pinned bytes in storage without returning private source code."""
        result = await self.session.execute(
            text(f"""
                SELECT source_id, version, kind, name, digest, program_contract,
                       {_VALID_CONTENT} AS verified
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
        return row

    async def lock_direct_source(self, owner, source_id):
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 71))"),
            {"key": f"{owner}:{source_id}"},
        )

    async def register_direct_revision(self, owner, source_id, version, draft):
        params = {
            "owner": owner,
            "id": source_id,
            "version": version,
            **draft.model_dump(),
            "digest": draft.content_digest(),
            "program_contract": draft.program_contract.model_dump(mode="json"),
        }
        params["program_contract_json"] = json.dumps(params["program_contract"])
        await self.lock_direct_source(owner, source_id)
        # A retry of any committed revision succeeds even after a newer edit.
        previous = (
            (
                await self.session.execute(
                    text("""
            SELECT source_id,version,kind,name,digest,program_contract,withdrawn_at,
                   program_contract = CAST(:program_contract_json AS jsonb) AND NOT EXISTS (
                      SELECT FROM workbench_program_environment_selections x
                      WHERE x.owner_actor_id=s.owner_actor_id AND x.source_id=s.source_id
                        AND x.version=s.version
                   ) AS same_contract
            FROM workbench_registry_sources s
            WHERE owner_actor_id=:owner AND source_id=:id AND version<=:version
            ORDER BY version DESC LIMIT 1
        """),
                    params,
                )
            )
            .mappings()
            .first()
        )
        if (
            previous
            and previous["version"] == version
            and previous["withdrawn_at"] is not None
        ):
            raise StaleStateVersion("Registered source was withdrawn")
        if previous and previous["version"] == version:
            # JSON booleans and numbers are distinct even when Python considers
            # their values equal. Ignore object key ordering on an exact retry.
            if not previous["same_contract"] or any(
                previous[k] != params[k] for k in ("name", "kind", "digest")
            ):
                raise IdempotencyConflict(
                    "This source version already has different content"
                )
            return {
                k: previous[k]
                for k in (
                    "source_id",
                    "version",
                    "kind",
                    "name",
                    "digest",
                    "program_contract",
                )
            }
        expected = previous["version"] + 1 if previous else 1
        if version != expected or (previous and previous["kind"] != draft.kind):
            raise StaleStateVersion(
                "Expected the next revision of the same registered source"
            )
        return (
            (
                await self.session.execute(
                    text("""
            INSERT INTO workbench_registry_sources(owner_actor_id, source_id, version, kind, name, content, digest, program_contract)
            VALUES (:owner,:id,:version,:kind,:name,:content,:digest,CAST(:program_contract_json AS jsonb))
            RETURNING source_id,version,kind,name,digest,program_contract
        """),
                    params,
                )
            )
            .mappings()
            .one()
        )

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
            WHERE {_EXACT_REVISION} AND (s.erased_at IS NOT NULL OR {_VALID_CONTENT})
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
        return request
