"""Provider metadata for a single owner-bound setup. Never retain a raw callback."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.oauth import Authorization, SetupRef
from app.domain.workbench.capabilities import CapabilityError
from app.infrastructure.workbench.mcp_intake import one


class Authorizations:
    session: AsyncSession

    async def register_authorization(
        self, owner, body, provider, state, verifier, redirect
    ):
        await self.session.execute(
            text("""
            INSERT INTO workbench_mcp_oauth(state_hash,owner_actor_id,operation_id,provider_id,locale,
                binding,redirect_uri,expires_at,verifier,requested)
            VALUES(:state,:owner,:op,:provider,:locale,:binding,:redirect,clock_timestamp()+interval '10 minutes',
                :verifier,:requested)
            """),
            dict(
                state=state,
                owner=owner,
                op=body.operation_id,
                provider=provider.provider_id,
                locale=body.locale,
                binding=provider.binding(),
                redirect=redirect,
                verifier=verifier,
                requested=list(provider.scopes),
            ),
        )

    async def overdue_authorizations(self, owner):
        result = await self.session.execute(
            text("""
            SELECT operation_id,handoff_id FROM workbench_mcp_oauth
              JOIN workbench_mcp_setups USING(owner_actor_id,operation_id)
            WHERE owner_actor_id=:owner AND status='authorizing' AND expires_at<=statement_timestamp()
            ORDER BY operation_id FOR UPDATE
            """),
            dict(owner=owner),
        )
        return [SetupRef(**row) for row in result.mappings()]

    async def locked_authorization(
        self, owner, *, state=None, provider=None, operation=None
    ):
        if operation:
            lookup = "operation_id=:op"
            args = dict(op=operation)
        else:
            lookup = "state_hash=:state AND provider_id=:provider"
            args = dict(state=state, provider=provider)
        row = await one(
            self.session,
            f"""
            SELECT operation_id,handoff_id,connection_name,service_id::text,service_revision,
                target_id::text,target_revision,expected_subject,connection_id,revision,discovery_id,request_digest,
                status,provider_id,locale,binding,redirect_uri,expires_at<=clock_timestamp() expired,
                verifier,requested,callback_digest
            FROM workbench_mcp_oauth JOIN workbench_mcp_setups USING(owner_actor_id,operation_id)
            WHERE owner_actor_id=:owner AND {lookup} FOR UPDATE
        """,
            owner=owner,
            **args,
        )
        if not row:
            raise CapabilityError(
                "Check the original authorization with the same account"
            )
        return Authorization(**row)

    async def consume_verifier(self, owner, operation, fingerprint):
        taken = await one(
            self.session,
            """
            UPDATE workbench_mcp_oauth SET verifier=NULL,callback_digest=:digest,claimed_at=clock_timestamp()
            WHERE owner_actor_id=:owner AND operation_id=:op AND verifier IS NOT NULL RETURNING operation_id
        """,
            owner=owner,
            op=operation,
            digest=fingerprint,
        )
        if not taken:
            raise CapabilityError("Check the original authorization")

    async def record_grant(self, owner, op, scopes):
        await self.session.execute(
            text("""
            UPDATE workbench_mcp_oauth SET granted=:scopes
            WHERE owner_actor_id=:owner AND operation_id=:op AND granted IS NULL
        """),
            dict(owner=owner, op=op, scopes=scopes),
        )

    async def record_revocation(self, owner, op, status):
        await self.session.execute(
            text("""
            UPDATE workbench_mcp_oauth SET revocation=:status
            WHERE owner_actor_id=:owner AND operation_id=:op AND revocation<>'confirmed'
        """),
            dict(owner=owner, op=op, status=status),
        )
