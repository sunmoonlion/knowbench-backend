"""Private environment requests pinned to an owner's immutable program revision."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.registry_sources import SourceRevision

# Read only the owner's receipt, never program text or internal setup data.
_RECEIPT = """
    r.id AS request_id, r.source_id, r.source_version AS version,
    r.source_digest AS digest, r.environment, r.state, r.public_reason,
    r.revision, r.submitted_at, r.updated_at
"""


class ProgramEnvironmentRequestRepositoryMixin:
    session: AsyncSession

    async def program_environment_request_for_revision(
        self, owner, source_id, version, source_digest
    ):
        result = await self.session.execute(
            text(f"""
                SELECT {_RECEIPT} FROM workbench_program_environment_requests r
                WHERE owner_actor_id=:owner AND source_id=:source_id
                  AND source_version=:version AND source_digest=:source_digest
            """),
            dict(
                owner=owner,
                source_id=source_id,
                version=version,
                source_digest=source_digest,
            ),
        )
        return result.mappings().one_or_none()

    async def submit_program_environment_request(
        self, owner, operation_id, source: SourceRevision
    ):
        if source.program_contract is None:
            raise ValueError("Expected the immutable program contract")
        source_id = source.source_id
        version = source.version
        source_digest = source.digest
        environment_value = source.program_contract.environment.model_dump(mode="json")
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
            request = await self.program_environment_request_for_revision(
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
