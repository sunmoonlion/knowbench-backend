"""One lock per commission. Read task snapshots only after acquiring that lock."""

from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.commission_budget import CommissionBudget
from app.domain.workbench.errors import StaleStateVersion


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
           sum((SELECT count(*) FROM workbench_attempts a WHERE a.task_id=t.id
             AND a.refs->'usage_pending' IS NOT NULL)) AS pending,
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
        return CommissionBudget(
            str(root.root_id),
            sums.currency,
            root.decision,
            root.ceiling,
            sums.used,
            sums.held,
            int(sums.pending),
            sums.members,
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
