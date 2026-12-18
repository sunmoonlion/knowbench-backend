"""Credentials are fetched only for an exact owner, connection, revision and purpose."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.connection_credentials import Credential
from app.infrastructure.workbench.mcp_intake import one


class AccountCredentials:
    session: AsyncSession

    async def save_account_credential(self, owner, asset_id, credential):
        await self.session.execute(
            text("""
             DELETE FROM workbench_mcp_credentials WHERE owner_actor_id=:owner AND connection_id=:id
            """),
            dict(owner=owner, id=asset_id),
        )
        if credential is not None:
            await self.session.execute(
                text("""
                INSERT INTO workbench_mcp_credentials (ref,owner_actor_id,connection_id,ciphertext)
                VALUES(:ref,:owner,:id,:ciphertext)
                """),
                dict(
                    ref=credential.ref,
                    owner=owner,
                    id=asset_id,
                    ciphertext=credential.ciphertext,
                ),
            )

    async def account_credential(self, owner, asset, *, maintenance=False):
        if asset.get("status") != "active" and not (
            maintenance and asset.get("status") == "disabled"
        ):
            raise CapabilityError("The account is unavailable")
        record = await one(
            self.session,
            """
            SELECT c.ref,c.ciphertext,c.generation FROM workbench_mcp_credentials c
            JOIN workbench_capability_assets a ON a.id=c.connection_id AND a.owner_actor_id=c.owner_actor_id
                 AND a.credential_ref=c.ref
            WHERE a.id=:asset AND a.kind='connection' AND a.owner_actor_id=:owner
              AND a.revision=:revision AND c.ref=:ref
              AND (a.status='active' OR (:maintenance AND a.status='disabled'))
        """,
            owner=owner,
            asset=asset["id"],
            revision=asset["revision"],
            ref=asset.get("credential_ref"),
            maintenance=maintenance,
        )
        if not record:
            raise CapabilityError("The current account has no available credential")
        return Credential(record.ref, record.ciphertext), record.generation

    async def credential_matches(self, owner, asset, generation):
        record = await one(
            self.session,
            """
            SELECT 1 FROM workbench_mcp_credentials
            WHERE owner_actor_id=:owner AND connection_id=:id AND ref=:ref AND generation=:generation
        """,
            owner=owner,
            id=asset["id"],
            ref=asset.get("credential_ref"),
            generation=generation,
        )
        return record is not None

    async def rotate_account_credential(self, owner, asset, version, sealed):
        record = await one(
            self.session,
            """
            UPDATE workbench_mcp_credentials c SET ciphertext=:sealed,generation=generation+1,changed_at=clock_timestamp()
            FROM workbench_capability_assets a
            WHERE a.id=:asset AND a.owner_actor_id=:owner AND a.revision=:revision AND a.status='active'
              AND c.ref=:ref AND c.generation=:version AND a.credential_ref=c.ref
              AND c.connection_id=a.id AND c.owner_actor_id=a.owner_actor_id RETURNING c.generation
        """,
            owner=owner,
            asset=asset["id"],
            revision=asset["revision"],
            ref=sealed.ref,
            version=version,
            sealed=sealed.ciphertext,
        )
        if not record:
            raise CapabilityError("Credential changed during rotation")
        return record.generation
