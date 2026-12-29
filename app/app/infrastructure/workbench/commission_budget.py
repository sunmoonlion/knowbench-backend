"""One lock per commission. Read task snapshots only after acquiring that lock."""

from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.commission_budget import CommissionBudget
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.pending_charges import coverage


def pending_script(alias: str) -> str:
    """The same unresolved reservation drives the run sheet and the commission list."""
    return f"""{alias}.script_call_id IS NOT NULL AND {alias}.entry='reserve'
            AND NOT EXISTS (SELECT FROM workbench_budget_ledger cleared
                 WHERE cleared.script_call_id={alias}.script_call_id
                   AND cleared.task_id={alias}.task_id AND cleared.attempt_id={alias}.attempt_id
                   AND cleared.entry='consume')"""


# Keep full call arguments, outputs and transcripts out of the budget read.
PENDING = text(f"""
WITH members AS (
    SELECT m.root_id,t.id AS task_id,t.owner_actor_id,t.budget->>'currency' AS currency,
      (t.budget->>'reserved')::numeric AS held,
      greatest(0, (live.budget_allocated->>'amount')::numeric -
          coalesce((live.budget_consumed->>'amount')::numeric,0)) AS active
    FROM workbench_budget_members m JOIN workbench_tasks t ON m.task_id=t.id
    LEFT JOIN workbench_attempts live ON live.id=t.active_attempt_id
    WHERE m.root_id=:root
)
SELECT m.*, 'model' AS kind,a.id AS attempt_id,a.model,a.model_provider AS provider,
       a.refs->'usage_pending' AS pending,a.refs->'instruction_quote' AS quote,
       a.refs->'instruction_request' AS claim,a.refs->>'runtime_turn_id' AS turn_id,
       (a.budget_allocated->>'amount')::numeric AS amount,
       NOT EXISTS (SELECT FROM workbench_budget_ledger b
                    WHERE b.task_id=m.task_id AND b.attempt_id=a.id AND b.script_call_id IS NULL
                     AND b.entry IN ('release','consume'))
       AND (SELECT coalesce(sum(b.amount),0) FROM workbench_budget_ledger b
              WHERE b.task_id=m.task_id AND b.attempt_id=a.id AND b.script_call_id IS NULL
                AND b.entry='reserve')=(a.budget_allocated->>'amount')::numeric AS intact,
       NULL::uuid AS reference, NULL AS digest,NULL AS funding,NULL::uuid AS reservation,NULL::jsonb AS request
FROM members m JOIN workbench_attempts a ON a.task_id=m.task_id
WHERE a.refs ? 'usage_pending'
UNION ALL
SELECT m.*,'script',b.attempt_id,NULL,NULL,NULL,b.script_evidence,c.detail->'script_quote',NULL,b.amount,
       c.task_id=m.task_id AND c.attempt_id=b.attempt_id AND c.owner_actor_id=m.owner_actor_id
       AND NOT EXISTS (SELECT FROM workbench_budget_ledger released
                       WHERE released.script_call_id=b.script_call_id AND released.entry='release'),
       b.script_call_id,c.digest,f.state,f.reservation,f.request
FROM members m JOIN workbench_budget_ledger b ON b.task_id=m.task_id
LEFT JOIN workbench_calls c ON c.id=b.script_call_id
LEFT JOIN workbench_script_funding f ON f.reference=b.script_call_id
WHERE {pending_script("b")}
""")


class CommissionBudgets:
    session: AsyncSession

    async def lock_budget(self, task_id: str):
        member = (
            await self.session.execute(
                text("""
          SELECT w.* FROM workbench_budget_members m
          JOIN workbench_budget_members w ON w.task_id=m.root_id
          WHERE m.task_id=:task FOR UPDATE OF w"""),
                dict(task=task_id),
            )
        ).one_or_none()
        if member is None:
            raise StaleStateVersion("Missing work budget relationship")
        return member

    async def commission_budget(self, task_id: str) -> CommissionBudget:
        root = await self.lock_budget(task_id)
        sums = (
            await self.session.execute(
                text("""
         SELECT count(*) AS members, min(t.budget->>'currency') AS currency,
           sum((t.budget->>'reserved')::numeric) AS held,
           sum((t.budget->>'used')::numeric) AS used,
           bool_and(t.owner_actor_id=p.owner_actor_id AND t.tenant=p.tenant
             AND t.budget->>'currency'=p.budget->>'currency'
             AND t.budget ?& array['reserved','used']) AS verified
         FROM workbench_budget_members m JOIN workbench_tasks t ON t.id=m.task_id
         JOIN workbench_tasks p ON p.id=m.root_id WHERE m.root_id=:root
        """),
                dict(root=root.root_id),
            )
        ).one()
        if not sums.verified:
            raise StaleStateVersion("Inconsistent commission allocations")
        outstanding = [
            dict(row)
            for row in (
                await self.session.execute(PENDING, dict(root=root.root_id))
            ).mappings()
        ]
        return CommissionBudget(
            str(root.root_id),
            sums.currency,
            root.decision,
            root.ceiling,
            sums.used,
            sums.held,
            len(outstanding),
            sums.members,
            coverage(outstanding),
            any(str(row["task_id"]) == task_id for row in outstanding),
        )

    async def bind_budget(self, task: dict, parent: str | None, confirmed: bool):
        task_id = task["id"]
        # Seal the request with its original allocation. Reopening a receipt
        # cannot depend on a later change to the task's dispatch key.
        key = (
            task["idempotency_key"]
            if task["profile_id"] == "FIND_EXPERT"
            and str(task["profile_version"]) == "5"
            and task["idempotency_key"].startswith("expert-request-")
            else None
        )
        cap = task["budget"].get("limit")
        amount = Decimal(str(cap)) if cap is not None else None
        if parent is None:
            if confirmed:
                raise StaleStateVersion("Missing commission for execution")
            await self.session.execute(
                text("""
              INSERT INTO workbench_budget_members(task_id,root_id,decision,ceiling,received_key)
              VALUES(:id,:id,:kind,:cap,:key)"""),
                dict(
                    id=task_id,
                    key=key,
                    cap=amount,
                    kind="initial" if amount is not None else "unset",
                ),
            )
            return
        root = await self.lock_budget(parent)
        if root.decision not in ("initial", "unset"):
            raise StaleStateVersion("This commission no longer accepts new allocations")
        result = await self.session.scalar(
            text("""
           INSERT INTO workbench_budget_members(task_id,root_id,decision,received_key)
           SELECT c.id,r.id,'member',:key FROM workbench_tasks c
            JOIN workbench_tasks r ON c.owner_actor_id=r.owner_actor_id AND c.tenant=r.tenant
             AND c.project_id IS NOT DISTINCT FROM r.project_id
             AND c.budget->>'currency'=r.budget->>'currency'
           WHERE c.id=:task AND r.id=:root RETURNING task_id"""),
            dict(root=root.root_id, task=task_id, key=key),
        )
        if result is None:
            raise StaleStateVersion("Cannot reuse another owner's budget")
        if confirmed or (root.decision == "unset" and amount is not None):
            await self.session.execute(
                text("""
             UPDATE workbench_budget_members SET ceiling=:cap,
             approved_by=:task,decision=:kind WHERE task_id=:root"""),
                dict(
                    root=root.root_id,
                    cap=amount,
                    task=task_id if confirmed else None,
                    kind=("uncapped" if amount is None else "confirmed")
                    if confirmed
                    else "initial",
                ),
            )

    async def increase_commission_limit(self, task_id: str, amount: Decimal):
        root = await self.lock_budget(task_id)
        if amount <= 0 or not amount.is_finite() or root.ceiling is None:
            raise StaleStateVersion("No confirmed ceiling to increase")
        await self.session.execute(
            text("""
          UPDATE workbench_budget_members SET ceiling=ceiling+:amount WHERE task_id=:root
        """),
            dict(root=root.root_id, amount=amount),
        )
