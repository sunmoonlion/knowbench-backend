"""Append decisions per authorized operation, whole Skill or exact program entry."""

import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.resource_catalog import (
    Assignment,
    ResourceEdit,
    ResourceTarget,
    SpecialtyReceipt,
)


def _receipt(row: RowMapping) -> SpecialtyReceipt:
    return SpecialtyReceipt(
        classification=Assignment.model_validate(
            {key: row[key] for key in Assignment.model_fields}
        ),
        target=ResourceTarget(
            kind=row["kind"],
            asset_id=row["asset_id"],
            entry=row["entry"],
            revision=row["asset_revision"],
            definition=row["definition"],
        ),
    )


class ResourceSpecialties:
    session: AsyncSession

    async def resource_specialty_receipt(
        self, owner: str, operation: UUID, proof: str | None = None
    ) -> SpecialtyReceipt | None:
        if proof:
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,71))"),
                {"key": f"resource-specialty:{owner}:{operation}"},
            )
        row = (
            (
                await self.session.execute(
                    text("""SELECT * FROM workbench_resource_specialties
                WHERE owner_actor_id=:owner AND operation=:operation"""),
                    dict(owner=owner, operation=operation),
                )
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        if proof and row["request_hash"] != proof:
            raise IdempotencyConflict("Operation already used")
        return _receipt(row)

    async def save_resource_specialty(
        self,
        owner: str,
        body: ResourceEdit,
        proof: str,
        groups: dict[str, list[str]],
        paths: list[str],
    ) -> SpecialtyReceipt:
        row = (
            (
                await self.session.execute(
                    text("""INSERT INTO workbench_resource_specialties
                 (owner_actor_id,operation,request_hash,kind,asset_id,entry,definition,asset_revision,
                  revision,classification_revision,affiliations,paths)
             VALUES(:owner,:operation,:proof,:kind,:asset_id,:entry,:definition,:revision,
                    :next,:classification,CAST(:groups AS jsonb),:paths) RETURNING *"""),
                    dict(
                        owner=owner,
                        operation=body.operation,
                        proof=proof,
                        **body.target.model_dump(),
                        next=body.expected_revision + 1,
                        classification=body.classification_revision,
                        groups=json.dumps(groups),
                        paths=paths,
                    ),
                )
            )
            .mappings()
            .one()
        )
        return _receipt(row)
