from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.workbench.script_holds import outcome, request_hold
from app.infrastructure.workbench.transaction_support import _j
from app.infrastructure.workbench.usage_outbox import capture


class UsageLedger:
    session: AsyncSession

    async def ledger_append(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        entry: str,
        amount: Decimal,
        tokens: dict | None = None,
        note: str | None = None,
        actor_id: str | None = None,
        model_turn_id: str | None = None,
        script_call_id: str | None = None,
        script_evidence: dict | None = None,
    ) -> None:
        await self.session.execute(
            text("""insert into workbench_budget_ledger
                    (task_id,attempt_id,entry,amount,tokens,note,actor_id,model_turn_id,script_call_id,script_evidence)
                    values (:t,:a,:e,:m,cast(:k as jsonb),:n,:by,:turn,:call,cast(:evidence as jsonb))"""),
            {
                "t": task_id,
                "a": attempt_id,
                "e": entry,
                "m": amount,
                "k": _j(tokens or {}),
                "n": note,
                "by": actor_id,
                "turn": model_turn_id,
                "call": script_call_id,
                "evidence": _j(script_evidence)
                if script_evidence is not None
                else None,
            },
        )

        if script_call_id and script_evidence:
            if entry == "reserve" and script_evidence["payment"] == "simulation":
                await request_hold(self.session, script_call_id, script_evidence)
            if entry == "consume" and await outcome(
                self.session, script_call_id, script_evidence, amount
            ):
                await capture(self.session, script_call_id)

    async def script_budget_entries(self, call_id: str) -> dict:
        result = await self.session.execute(
            text(
                "SELECT task_id,attempt_id,entry,amount,script_evidence FROM workbench_budget_ledger WHERE script_call_id=:call"
            ),
            {"call": call_id},
        )
        return {row["entry"]: dict(row) for row in result.mappings()}

    async def ledger_list(self, task_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select * from workbench_budget_ledger where task_id = :t order by created_at, id"
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]
