"""Short cross-replica admission transactions. No connection spans external I/O."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.upstream_capacity import (
    BUDGET,
    LEASE_SECONDS,
    Reservation,
    Upstream,
)


class UpstreamLeases:
    session: AsyncSession

    async def reserve_upstream(
        self, owner: str, call_id: str, upstream: Upstream
    ) -> Reservation:
        # Serialize just the bounded count and insert. The caller's transaction
        # ends before negotiating with the provider. No lock while waiting.
        await self.session.execute(
            text("LOCK TABLE workbench_upstream_leases IN SHARE ROW EXCLUSIVE MODE")
        )
        await self.session.execute(
            text(
                "DELETE FROM workbench_upstream_leases WHERE expires_at<=clock_timestamp()"
            )
        )
        params = {
            "owner": owner,
            "call": call_id,
            "connection": upstream.connection,
            "provider": upstream.provider,
            "account": upstream.account,
            "ttl": LEASE_SECONDS,
            "max_total": BUDGET.total,
            "max_owner": BUDGET.owner,
            "max_work": BUDGET.work,
            "max_account": BUDGET.account,
            "max_connection": BUDGET.connection,
            "max_provider": BUDGET.provider,
        }
        result = await self.session.scalar(
            text("""
            WITH candidate AS (
                SELECT c.id, c.owner_actor_id, coalesce(m.root_id,c.task_id,c.session_id) AS work_id
                FROM workbench_calls c
                LEFT JOIN workbench_budget_members m ON m.task_id=c.task_id
                WHERE c.id=:call AND c.owner_actor_id=:owner AND c.origin='managed'
                  AND c.status='dispatching' AND c.connection_id=:connection
                  AND NOT EXISTS (SELECT FROM workbench_upstream_leases WHERE call_id=:call)
            ), admitted AS (
                INSERT INTO workbench_upstream_leases
                  (call_id,owner_actor_id,work_id,connection_id,provider_key,account_key,expires_at)
                SELECT c.id,c.owner_actor_id,c.work_id,:connection,:provider,:account,
                       clock_timestamp()+make_interval(secs=>:ttl)
                FROM candidate c
                WHERE (SELECT count(*)<:max_total
                     AND count(*) FILTER (WHERE owner_actor_id=c.owner_actor_id)<:max_owner
                     AND count(*) FILTER (WHERE work_id=c.work_id)<:max_work
                     AND count(*) FILTER (WHERE connection_id=:connection)<:max_connection
                     AND count(*) FILTER (WHERE provider_key=:provider)<:max_provider
                     AND count(*) FILTER (WHERE account_key=:account)<:max_account
                   FROM workbench_upstream_leases)
                RETURNING call_id
            )
            SELECT CASE WHEN EXISTS (SELECT FROM admitted) THEN 'claimed'
                        WHEN EXISTS (SELECT FROM candidate) THEN 'occupied'
                        ELSE 'obsolete' END
        """),
            params,
        )
        return Reservation(result)

    async def release_upstream(self, owner: str, call_id: str) -> None:
        await self.session.execute(
            text("""
            DELETE FROM workbench_upstream_leases WHERE owner_actor_id=:owner AND call_id=:call
        """),
            {"owner": owner, "call": call_id},
        )
