from __future__ import annotations

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import (
    KnowbotTestConflict,
    TestCleanupPending,
)
from app.infrastructure.workbench.transaction_support import _j
from app.infrastructure.workbench.trial_retention import retire_trial_sessions

# 孵化一轮的两列 JSON：knowlab 交来的请求、合契约的交回物
INCUBATION_JSON = frozenset({"request", "handback"})


class MethodTrials:
    session: AsyncSession
    actor_for_subject: Callable[..., Awaitable[str | None]]
    formal_validation: Callable[..., Awaitable[dict | None]]

    async def record_instruction_rate(
        self, owner: str, policy: str, tariff: dict[str, Any]
    ) -> None:
        await self.session.execute(
            text("""INSERT INTO workbench_instruction_rates (owner_actor_id, policy, tariff)
              VALUES (:owner, :policy, cast(:tariff as jsonb))
              ON CONFLICT (owner_actor_id, policy) DO NOTHING"""),
            {"owner": owner, "policy": policy, "tariff": _j(tariff)},
        )

    async def instruction_rates(
        self, owner: str, policies: list[str]
    ) -> list[dict[str, Any]]:
        result = await self.session.execute(
            text("""SELECT tariff FROM workbench_instruction_rates
                    WHERE owner_actor_id = :owner AND policy = ANY(:policies)"""),
            {"owner": owner, "policies": policies},
        )
        return list(result.scalars())

    async def insert_test_run(
        self, run: dict[str, Any], cases: list[dict[str, Any]]
    ) -> None:
        cols = list(run)
        inserted = await self.session.execute(
            text(
                f"insert into workbench_test_runs ({', '.join(cols)}) values ("
                + ", ".join(
                    f"cast(:{c} as jsonb)" if c == "request" else f":{c}" for c in cols
                )
                + ") on conflict (run_id) do nothing returning run_id"
            ),
            {c: (_j(run[c]) if c == "request" else run[c]) for c in cols},
        )
        if inserted.scalar_one_or_none() is None:
            prior = await self.get_test_run(run["run_id"])
            if prior is None or (prior["caller"], prior["digest"]) != (
                run["caller"],
                run["digest"],
            ):
                raise KnowbotTestConflict(
                    "this run id was submitted with other content", run_id=run["run_id"]
                )
            return
        for case in cases:
            await self.session.execute(
                text(
                    """insert into workbench_test_cases (run_id, case_id, position)
                       values (:r, :c, :p)"""
                ),
                {"r": run["run_id"], "c": case["case_id"], "p": case["position"]},
            )

    async def get_test_run(
        self, run_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                "select * from workbench_test_runs where run_id = :r"
                + (" for update" if for_update else "")
            ),
            {"r": run_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def list_test_runs(
        self, *, statuses: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select * from workbench_test_runs where status = any(:s)
                   order by created_at"""
            ),
            {"s": list(statuses)},
        )
        return [dict(m) for m in r.mappings().all()]

    async def update_test_run(self, run_id: str, **changes: Any) -> None:
        allowed = {
            "status",
            "spent",
            "waited_seconds",
            "error",
            "started_at",
            "finished_at",
            "cleanup_after",
            "blocked_reason",
            "blocked_logged_at",
        }
        assert set(changes) <= allowed, sorted(set(changes) - allowed)
        sets = ", ".join(f"{k} = :{k}" for k in changes)
        await self.session.execute(
            text(f"update workbench_test_runs set {sets} where run_id = :run_id"),
            {**changes, "run_id": run_id},
        )

    async def test_run_awaits_script_meter(self, run_id: str) -> bool:
        """Only a terminal script with an open reservation can delay the evidence seal."""
        return bool(
            await self.session.scalar(
                text("""
            SELECT EXISTS (
                SELECT FROM workbench_test_cases tc
                JOIN workbench_budget_ledger h ON h.task_id=tc.task_id AND h.entry='reserve'
                JOIN workbench_calls c ON c.id=h.script_call_id AND c.task_id=h.task_id
                WHERE tc.run_id=:run_id AND c.status IN ('succeeded','failed')
                  AND NOT EXISTS (SELECT FROM workbench_budget_ledger d
                    WHERE d.script_call_id=h.script_call_id AND d.entry='consume')
            )
        """),
                {"run_id": run_id},
            )
        )

    async def test_run_spent(self, run_id: str) -> Decimal:
        """Read the known cost without rewriting historical test results."""
        result = await self.session.execute(
            text(
                """select greatest(r.spent, (
                     select coalesce(sum((t.budget->>'used')::numeric), 0)
                     from workbench_test_cases c
                     join workbench_tasks t on t.id = c.task_id
                     where c.run_id = r.run_id and c.result is not null
                   )) from workbench_test_runs r where r.run_id = :r"""
            ),
            {"r": run_id},
        )
        return Decimal(result.scalar_one())

    async def reconcile_test_run_spent(self, run_id: str) -> None:
        # Serialize competing snapshots before summing. Only recorded cases are
        # included: progress adds the active case separately. Costs are monotonic;
        # keep the durable total after task retention deletes the source rows.
        await self.get_test_run(run_id, for_update=True)
        await self.update_test_run(run_id, spent=await self.test_run_spent(run_id))

    async def update_test_run_if_active(self, run_id: str, **changes: Any) -> bool:
        """只在测试还在跑（accepted、running、waiting）时改：knowlab 已经取消的不改回别的
        状态（推进器与取消同时到时不互相盖）。回改没改成。"""
        allowed = {
            "status",
            "spent",
            "error",
            "started_at",
            "finished_at",
            "cleanup_after",
            "blocked_reason",
        }
        assert set(changes) <= allowed, sorted(set(changes) - allowed)
        sets = ", ".join(f"{k} = :{k}" for k in changes)
        r = await self.session.execute(
            text(
                f"""update workbench_test_runs set {sets} where run_id = :run_id
                    and status in ('accepted', 'running', 'waiting')
                    returning run_id"""
            ),
            {**changes, "run_id": run_id},
        )
        return r.first() is not None

    async def test_run_for_task(self, task_id: str) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select r.* from workbench_test_runs r
                   join workbench_test_cases c on c.run_id = r.run_id
                   where c.task_id = :t"""
            ),
            {"t": task_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def test_case_ref(self, task_id: str) -> str | None:
        """测试用例委托在 knowbase 那边的授权 ref：knowlab 签这条用例的测试授权用的
        `<run_id>:<case_id>`（knowlab knowbot_test_data.with_test_set 这么拼；契约里用例
        不带 ref，run_id、case_id 在交来的请求里本就有）。"""
        r = await self.session.execute(
            text(
                """select run_id, case_id from workbench_test_cases
                   where task_id = :t limit 1"""
            ),
            {"t": task_id},
        )
        row = r.first()
        return f"{row[0]}:{row[1]}"[:255] if row else None

    async def is_test_session(self, session_id: str) -> bool:
        r = await self.session.execute(
            text("select 1 from workbench_test_cases where session_id = :s limit 1"),
            {"s": session_id},
        )
        return r.first() is not None

    # ---------- 作为运行方跑孵化的一轮（专家孵化方案第八节）----------
    async def insert_incubation(self, row: dict[str, Any]) -> None:
        cols = list(row)
        await self.session.execute(
            text(
                f"insert into workbench_incubations ({', '.join(cols)}) values ("
                + ", ".join(
                    f"cast(:{c} as jsonb)" if c in INCUBATION_JSON else f":{c}"
                    for c in cols
                )
                + ") on conflict (incubation_id) do nothing"
            ),
            {c: (_j(row[c]) if c in INCUBATION_JSON else row[c]) for c in cols},
        )

    async def get_incubation(
        self, incubation_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                "select * from workbench_incubations where incubation_id = :i"
                + (" for update" if for_update else "")
            ),
            {"i": incubation_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def list_incubations(
        self, *, statuses: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select * from workbench_incubations where status = any(:s)
                   order by created_at"""
            ),
            {"s": list(statuses)},
        )
        return [dict(m) for m in r.mappings().all()]

    async def update_incubation(self, incubation_id: str, **changes: Any) -> None:
        allowed = {
            "status",
            "spent",
            "error",
            "waiting_for",
            "started_at",
            "finished_at",
            "project_id",
            "session_id",
            "task_id",
            "handback",
        }
        assert set(changes) <= allowed, sorted(set(changes) - allowed)
        sets = ", ".join(
            f"{k} = cast(:{k} as jsonb)" if k in INCUBATION_JSON else f"{k} = :{k}"
            for k in changes
        )
        await self.session.execute(
            text(
                f"update workbench_incubations set {sets}"
                " where incubation_id = :incubation_id and status in ('queued','running')"
            ),
            {
                **{
                    k: (_j(v) if k in INCUBATION_JSON and v is not None else v)
                    for k, v in changes.items()
                },
                "incubation_id": incubation_id,
            },
        )

    async def list_test_cases(
        self, run_id: str, *, case_id: str | None = None
    ) -> list[dict[str, Any]]:
        predicate = " AND case_id=:case_id" if case_id is not None else ""
        # 不带 outputs：每条最多 2 MB，推进器每 5 秒、knowlab 每次刷新都走这里（审读 10-19）
        r = await self.session.execute(
            text(
                """select run_id, case_id, position, project_id, session_id, task_id,
                          result, waiting_since, waited_seconds,
                          partial_delivery->'report' as branch_report
                   from workbench_test_cases where run_id = :r"""
                + predicate
                + " order by position"
            ),
            {"r": run_id, "case_id": case_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def get_test_case_outputs(
        self, run_id: str, case_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select outputs from workbench_test_cases
                   where run_id = :r and case_id = :c"""
            ),
            {"r": run_id, "c": case_id},
        )
        return r.scalar_one_or_none()

    async def test_branch_delivery(self, run_id: str, case_id: str, step: str):
        result = await self.session.execute(
            text("""SELECT result->>'task_id' AS task_id, result->>'outcome' AS outcome,
                           partial_delivery->'report' AS report,
                           partial_delivery->'outputs'->cast(:step AS text) AS outputs,
                           partial_delivery->'receipts'->>cast(:step AS text) AS received_at,
                           partial_delivery->'reviews'->cast(:step AS text) AS review
                    FROM workbench_test_cases WHERE run_id=:run AND case_id=:case"""),
            {"run": run_id, "case": case_id, "step": step},
        )
        return result.mappings().first()

    async def sealed_step_outputs(self, owner, run_id, case_id, repetition, step):
        # Project only the accepted slot's output from the immutable execution evidence.
        result = await self.session.execute(
            text("""SELECT item->'outputs'
                    FROM workbench_formal_validations v
                    CROSS JOIN LATERAL jsonb_array_elements(v.execution_evidence->'cases') c
                    CROSS JOIN LATERAL jsonb_array_elements(c->'steps') item
                    WHERE v.owner_actor_id=:owner AND v.run_id=:run
                    AND c->>'validated'='true' AND c#>>'{result,case_id}'=:case
                    AND c#>>'{result,repetition}'=:rep AND item->>'slot'=:step"""),
            {
                "owner": owner,
                "run": run_id,
                "case": case_id,
                "rep": str(repetition),
                "step": step,
            },
        )
        return result.scalar_one_or_none()

    async def save_branch_review(self, run_id, case_id, step, review):
        # The caller holds the run lock and has compared the previous draft digest.
        await self.session.execute(
            text("""UPDATE workbench_test_cases SET partial_delivery = jsonb_set(
                         partial_delivery, '{reviews}',
                         coalesce(partial_delivery->'reviews', '{}'::jsonb)
                         || jsonb_build_object(cast(:step AS text), cast(:review AS jsonb)))
                    WHERE run_id=:run AND case_id=:case"""),
            {"run": run_id, "case": case_id, "step": step, "review": _j(review)},
        )

    async def receive_test_branch(
        self, run_id: str, case_id: str, step: str, timestamp: str
    ):
        # FormalExecutions holds the run row lock throughout receipt creation.
        await self.session.execute(
            text("""UPDATE workbench_test_cases SET partial_delivery = jsonb_set(
                        jsonb_set(partial_delivery, ARRAY['receipts', cast(:step AS text)],
                                  to_jsonb(cast(:stamp AS text))),
                        '{report,received}', (partial_delivery#>'{report,received}') ||
                                             jsonb_build_array(cast(:step AS text)))
                    WHERE run_id=:run AND case_id=:case"""),
            {"run": run_id, "case": case_id, "step": step, "stamp": timestamp},
        )

    async def update_test_case(self, run_id: str, case_id: str, **changes: Any) -> None:
        allowed = {
            "project_id",
            "session_id",
            "task_id",
            "result",
            "outputs",
            "partial_delivery",
            "waiting_since",
            "waited_seconds",
        }
        assert set(changes) <= allowed, sorted(set(changes) - allowed)
        json_columns = ("result", "outputs", "partial_delivery")
        sets = ", ".join(
            f"{k} = cast(:{k} as jsonb)" if k in json_columns else f"{k} = :{k}"
            for k in changes
        )
        params = {
            k: (_j(v) if k in json_columns and v is not None else v)
            for k, v in changes.items()
        }
        await self.session.execute(
            text(
                f"update workbench_test_cases set {sets}"
                " where run_id = :run_id and case_id = :case_id"
            ),
            {**params, "run_id": run_id, "case_id": case_id},
        )

    async def get_test_answer(
        self, run_id: str, question_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select * from workbench_test_answers
                   where run_id = :r and question_id = :q"""
            ),
            {"r": run_id, "q": question_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def insert_test_answer(
        self, run_id: str, question_id: str, answer: dict[str, Any], answered_by: str
    ) -> None:
        await self.session.execute(
            text(
                """insert into workbench_test_answers
                   (run_id, question_id, answer, answered_by)
                   values (:r, :q, cast(:a as jsonb), :b)"""
            ),
            {"r": run_id, "q": question_id, "a": _j(answer), "b": answered_by},
        )

    async def expired_test_runs(self, now: Any) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select * from workbench_test_runs
                   where cleanup_after is not null and cleanup_after <= :n"""
            ),
            {"n": now},
        )
        return [dict(m) for m in r.mappings().all()]

    async def clear_test_outputs(self, finished_before: Any) -> None:
        await self.session.execute(
            text(
                """update workbench_test_cases set outputs = null
                   where outputs is not null and run_id in (
                     select run_id from workbench_test_runs
                     where finished_at is not null and finished_at < :b and cleanup_after is null)
                   and session_id is null and task_id is null
                   and retained_receipt is not null
                   and not exists (
                     select 1 from workbench_formal_methods m
                     join workbench_formal_validations v on v.run_id=m.run_id
                       and v.owner_actor_id=m.owner_actor_id
                     cross join lateral jsonb_array_elements(v.execution_evidence->'cases') c
                     where m.run_id::text=workbench_test_cases.run_id and c->>'validated'='true'
                       and c->>'outputs_digest' is not null and c->>'outputs' is null
                       and c->'result'->>'case_id' || ':' || (c->'result'->>'repetition')=workbench_test_cases.case_id
                   )"""
            ),
            {"b": finished_before},
        )

    async def purge_test_run(self, run_id: str) -> None:
        run = await self.get_test_run(run_id, for_update=True)
        if (
            run
            and (run.get("request") or {}).get("contract")
            == "knowlab/formal-method-execution/v1"
        ):
            owner = await self.actor_for_subject(run["owner_subject"])
            validation = await self.formal_validation(owner, run_id) if owner else None
            if not validation or validation.get("execution_evidence") is None:
                raise TestCleanupPending(
                    "Formal test evidence must be sealed before cleanup"
                )
            attempts = await self.session.execute(
                text("""select a.refs, t.original_input
                        from workbench_test_cases c
                        join workbench_tasks t on t.id = c.task_id
                        join workbench_attempts a on a.task_id = t.id
                        where c.run_id = :r"""),
                {"r": run_id},
            )
            for attempt in attempts.mappings():
                refs = attempt["refs"] or {}
                if refs.get("instruction_quote") and (
                    (refs.get("instruction_unit") or {}).get("pending")
                    or refs.get("usage_pending")
                    or (
                        refs.get("instruction_request")
                        and not refs.get("instruction_usage")
                    )
                ):
                    raise TestCleanupPending(
                        "Instruction usage and unit cleanup must be confirmed before purge"
                    )
                probe = refs.get("formal_model_probe")
                context = (attempt["original_input"] or {}).get("client_context") or {}
                if probe and (
                    refs.get("usage_pending")
                    or context.get("turn_open")
                    or not (probe.get("not_started") or probe.get("stop_confirmed"))
                ):
                    raise TestCleanupPending(
                        "Model test usage and stopped execution must be confirmed before cleanup"
                    )
        if (
            not run
            or not run.get("finished_at")
            or run["status"] in ("accepted", "running", "waiting")
        ):
            raise TestCleanupPending("The trial is not finished")
        # Preserve the cost of historical timeouts before their task rows expire.
        await self.reconcile_test_run_spent(run_id)
        await retire_trial_sessions(self.session, run_id)
        await self.session.execute(
            text(
                """update workbench_test_cases set session_id = null, task_id = null
                   where run_id = :r"""
            ),
            {"r": run_id},
        )
        await self.session.execute(
            text(
                "update workbench_test_runs set cleanup_after = null where run_id = :r"
            ),
            {"r": run_id},
        )
