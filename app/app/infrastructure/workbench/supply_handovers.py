from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict
from app.infrastructure.workbench.owner_visibility import (
    hidden_session,
    hidden_task,
)

# Recover only the historical planner/confirmation race: a confirmed supply
# phase was marked ready while its task still waits for data. Never revive a
# terminal task or infer confirmation from a pending proposal.
_SUPPLY_WAITING = """(
    r.status = 'waiting' or (
        r.status = 'ready' and t.state = 'WAITING' and t.waiting_reason = 'DATA'
        and r.demand_id is not null and r.confirmation_id is not null
        and r.next_check_at is not null
        and exists (
            select 1 from jsonb_array_elements(coalesce(r.detail->'requests', '[]'::jsonb)) req
            where req->>'status' = 'supplying'
              and coalesce(r.detail->'phase'->'requests', '[]'::jsonb) ? (req->>'id')
        )
    )
)"""


_RELEASE_DUE = f"""
    t.id = r.task_id and s.id = t.session_id and t.owner_actor_id=s.owner_actor_id
    and r.resolution_id is not null and r.grant_ref is not null
    and r.grants_released_at is null and r.release_note is distinct from 'ref_invalid'
    and t.state in ('SUCCEEDED', 'REJECTED', 'FAILED', 'CANCELLED')
    and r.status <> 'waiting' and (r.checking_until is null or r.checking_until <= now())
    and not {hidden_task("t")} and not {hidden_session("s")}
"""


class SupplyHandovers:
    session: AsyncSession

    async def signed_material_task(
        self,
        owner: str,
        reference: str,
        grant_id: str,
        material_id: str,
        version_no: int,
    ) -> str | None:
        rows = await self.session.scalars(
            text(f"""
            SELECT DISTINCT t.id FROM workbench_task_resolution r
              JOIN workbench_task_data d ON d.task_id=r.task_id
              JOIN workbench_tasks t ON t.id=r.task_id
              JOIN workbench_sessions s ON s.id=t.session_id
            WHERE t.owner_actor_id=:owner AND s.owner_actor_id=:owner
              AND r.grant_ref=:ref AND d.grant_id=:grant
              AND d.source='knowbase' AND d.grant_kind='delegation'
              AND d.item_id=:item AND d.version_no=:version
              AND NOT {hidden_task("t")} AND NOT {hidden_session("s")}
            LIMIT 2
        """),
            dict(
                owner=owner,
                ref=reference,
                grant=grant_id,
                item=material_id,
                version=version_no,
            ),
        )
        exact = rows.all()
        return str(exact[0]) if len(exact) == 1 else None

    async def material_session(self, owner: str, reference: str) -> str | None:
        rows = await self.session.scalars(
            text(f"""
            SELECT s.id FROM workbench_sessions s
            WHERE s.owner_actor_id=:owner AND s.knowbase_session_id=:ref
              AND NOT {hidden_session("s")} LIMIT 2
        """),
            dict(owner=owner, ref=reference),
        )
        exact = rows.all()
        return str(exact[0]) if len(exact) == 1 else None

    async def pin_task_data(
        self, task_id: str, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """钉进委托；运行中追加的（第四版 request_data 补齐后）接在已有的后面。"""
        r = await self.session.execute(
            text(
                "select coalesce(max(position) + 1, 0) from workbench_task_data"
                " where task_id = :t"
            ),
            {"t": task_id},
        )
        start = int(r.scalar_one())
        for position, item in enumerate(items, start=start):
            await self.session.execute(
                text(
                    """insert into workbench_task_data
                       (dataset_id, task_id, position, slot, source, item_id, grant_id,
                        grant_kind, name, media_type, size_bytes, sha256,
                        version_no, rendition_kind, rendition_no, rendition_sha256,
                        basis, basis_ref)
                       values (:d, :t, :p, :slot, :src, :item, :grant, :kind, :n,
                               :m, :b, :h, :vn, :rk, :rn, :rh, :basis, :bref)"""
                ),
                {
                    "vn": item.get("version_no"),
                    "rk": item.get("rendition_kind"),
                    "rn": item.get("rendition_no"),
                    "rh": item.get("rendition_sha256"),
                    "basis": item.get("basis"),
                    "bref": item.get("basis_ref"),
                    "d": item.get("dataset_id") or uuid.uuid4(),
                    "kind": item.get("grant_kind") or "delegation",
                    "t": task_id,
                    "p": position,
                    "slot": item.get("slot"),
                    "src": item["source"],
                    "item": item.get("item_id"),
                    "grant": item.get("grant_id"),
                    "n": item["name"],
                    "m": item["media_type"],
                    "b": int(item["size_bytes"]),
                    "h": item["sha256"],
                },
            )
        return await self.list_task_data(task_id)

    async def list_task_data(self, task_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                """select * from workbench_task_data where task_id = :t
                   order by position"""
            ),
            {"t": task_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def runs_to_release(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self.session.execute(
            text(f"""select r.task_id, r.grant_ref
                from workbench_task_resolution r, workbench_tasks t, workbench_sessions s
                where {_RELEASE_DUE}
                order by r.release_attempts, r.updated_at, r.task_id limit :n"""),
            {"n": limit},
        )
        return [{"task_id": str(r.task_id), "grant_ref": r.grant_ref} for r in rows]

    async def claim_run_release(self, task_id: str, ref: str) -> int | None:
        """Use the resolution lease so renewal and handback cannot own the same run."""
        return await self.session.scalar(
            text(f"""
            update workbench_task_resolution r
            set checking_until=now()+interval '2 minutes', release_note='pending',
                release_attempts=release_attempts+1
            from workbench_tasks t, workbench_sessions s
            where r.task_id=:task and r.grant_ref=:ref and {_RELEASE_DUE}
            returning r.release_attempts
        """),
            {"task": task_id, "ref": ref},
        )

    async def finish_run_release(
        self, task_id: str, ref: str, generation: int, outcome: str
    ) -> bool:
        if outcome not in {"released", "unknown", "ref_invalid"}:
            raise ValueError("Invalid release outcome")
        saved = await self.session.scalar(
            text("""
            update workbench_task_resolution
            set checking_until=null, release_note=nullif(:outcome,'released'),
                grants_released_at=case when :outcome='released' then now() end
            where task_id=:task and grant_ref=:ref and release_attempts=:generation
              and release_note='pending' and grants_released_at is null
            returning task_id"""),
            {"outcome": outcome, "task": task_id, "ref": ref, "generation": generation},
        )
        if not saved or outcome != "released":
            return False
        await self.session.execute(
            text("""
            update workbench_task_data set grant_released_at=now()
            where task_id=:task and grant_id is not null and grant_released_at is null
              and grant_kind='delegation'"""),
            {"task": task_id},
        )
        return True

    async def mark_grant_released(self, grant_id: str) -> None:
        """一条授权交还了（取消测试时交还用例委托凭的测试授权）。"""
        await self.session.execute(
            text(
                """update workbench_task_data set grant_released_at = now()
                   where grant_id = :g and grant_released_at is null"""
            ),
            {"g": grant_id},
        )

    async def record_deliveries(
        self, task_id: str, handback: str, files: list[tuple[str, str | None]]
    ) -> None:
        # Only the verified attempt can supply the run identity. Keep any
        # disagreement between the step hash and delivery hash unverified.
        if not files:
            return
        await self.session.execute(
            text("""
            INSERT INTO workbench_delivery_files
             (task_id,run_ref,path,status,artifact_id,handback_id,accepted_sha256)
            SELECT a.task_id,r.id::text,a.workspace_path,'workspace',a.id,h.id,
              CASE WHEN r.id IS NOT NULL AND (a.workspace_sha256 IS NULL OR a.workspace_sha256=:sha) THEN :sha END
            FROM workbench_artifacts a JOIN workbench_artifacts h ON h.task_id=a.task_id
            LEFT JOIN workbench_attempts r ON r.id=a.attempt_id AND r.task_id=a.task_id AND r.status='COMPLETED'
            WHERE a.id=:item AND a.task_id=:task AND a.workspace_path IS NOT NULL
              AND h.id=:handback AND h.name='handback'
        """),
            [
                dict(task=task_id, item=item, handback=handback, sha=sha)
                for item, sha in files
            ],
        )

    async def update_delivery(
        self,
        file_id: str,
        *,
        status: str,
        operation: str | None,
        confirmation_digest: str | None = None,
        reason: str | None = None,
        material_id: str | None = None,
        version_no: int | None = None,
        sha256: str | None = None,
    ) -> None:
        # Caller holds the task lock. No scheduled transition can write a personal file.
        try:
            await self.session.execute(
                text("""
                UPDATE workbench_delivery_files
                   SET status=:status,operation=:operation,last_error=:reason,
                       confirmation_digest=:confirmation_digest,material_id=:material,version_no=:version,sha256=:sha,
                       written_at=CASE WHEN CAST(:material AS varchar) IS NOT NULL THEN now() END
                 WHERE id=:id"""),
                dict(
                    id=file_id,
                    status=status,
                    operation=operation,
                    reason=reason,
                    confirmation_digest=confirmation_digest,
                    material=material_id,
                    version=version_no,
                    sha=sha256,
                ),
            )
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise IdempotencyConflict("Decision already in use") from exc
            raise

    async def list_task_outputs(self, task_id: str) -> list[dict[str, Any]]:
        rows = await self.session.execute(
            text("""
             SELECT f.*,a.version AS file_version,h.version AS delivery_revision,
                    h.created_at AS delivered_at
             FROM workbench_delivery_files f
             LEFT JOIN workbench_artifacts a ON a.id=f.artifact_id
             LEFT JOIN workbench_artifacts h ON h.id=f.handback_id
             WHERE f.task_id=:t ORDER BY f.path,f.created_at,f.id"""),
            {"t": task_id},
        )
        return [dict(r) for r in rows.mappings()]

    # ---------- 第四版：解析清单、等数据（SDD 0043 第三节）----------
    async def insert_task_resolution(self, row: dict[str, Any]) -> None:
        await self.session.execute(
            text(
                """insert into workbench_task_resolution
                   (task_id, resolution_id, revision, consumer, params, grant_ref,
                    confirmation_id, demand_id, picks, dropped, status, detail,
                    next_check_at, deadline)
                   values (:t, :rid, :rev, :c, cast(:params as jsonb), :ref, :conf,
                           :dem, cast(:picks as jsonb), cast(:dropped as jsonb), :st,
                           cast(:detail as jsonb), :nca, :dl)"""
            ),
            {
                "t": row["task_id"],
                "rid": row["resolution_id"],
                # 测试委托在第 0 步时没有 knowbase 的清单（SDD 0046 第三节）
                "rev": None if row["revision"] is None else int(row["revision"]),
                "c": row["consumer"],
                "params": json.dumps(row["params"], ensure_ascii=False),
                "ref": row["grant_ref"],
                "conf": row.get("confirmation_id"),
                "dem": row.get("demand_id"),
                "picks": json.dumps(row.get("picks") or {}, ensure_ascii=False),
                "dropped": json.dumps(row.get("dropped") or [], ensure_ascii=False),
                "st": row["status"],
                "detail": json.dumps(row.get("detail") or {}, ensure_ascii=False),
                "nca": row.get("next_check_at"),
                "dl": row.get("deadline"),
            },
        )

    async def resolution_target(
        self, owner: str, resolution_id: str
    ) -> tuple[str, str, str] | None:
        rows = (
            await self.session.execute(
                text(f"""
                SELECT t.id, r.grant_ref, r.consumer
                FROM workbench_task_resolution r JOIN workbench_tasks t ON t.id=r.task_id
                WHERE r.resolution_id=:key AND t.owner_actor_id=:owner
                    AND r.grant_ref IS NOT NULL AND NOT {hidden_task("t")}
                LIMIT 2
            """),
                dict(owner=owner, key=resolution_id),
            )
        ).all()
        if len(rows) != 1:
            return None
        row = rows[0]
        return str(row.id), row.grant_ref, row.consumer

    async def get_task_resolution(
        self, task_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                "select * from workbench_task_resolution where task_id = :t"
                + (" for update" if for_update else "")
            ),
            {"t": task_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def update_task_resolution(self, task_id: str, **fields: Any) -> None:
        allowed = {
            "revision",
            "status",
            "detail",
            "next_check_at",
            "checks",
            "demand_id",
            "confirmation_id",
            "deadline",
            "checking_until",
        }
        assert set(fields) <= allowed, set(fields) - allowed
        sets, values = [], {"t": task_id}
        for name, value in fields.items():
            if name == "detail":
                sets.append("detail = cast(:detail as jsonb)")
                values["detail"] = json.dumps(value, ensure_ascii=False, default=str)
            else:
                sets.append(f"{name} = :{name}")
                values[name] = value
        await self.session.execute(
            text(
                f"update workbench_task_resolution set {', '.join(sets)},"
                " updated_at = now() where task_id = :t"
            ),
            values,
        )

    async def due_task_resolutions(
        self, now: datetime, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """等数据、到了该查的时候的那几件（含委托已经结束的：要取消需求单）。"""
        r = await self.session.execute(
            text(
                f"""select r.*, t.state as task_state, t.owner_actor_id
                   from workbench_task_resolution r
                   join workbench_tasks t on t.id = r.task_id
                   where {_SUPPLY_WAITING} and r.next_check_at <= :now
                     and (r.checking_until is null or r.checking_until <= :now)
                   order by r.next_check_at limit :n"""
            ),
            {"now": now, "n": limit},
        )
        return [dict(m) for m in r.mappings().all()]

    async def claim_demand_resolutions(
        self, demand_id: str, *, owner_subject: str, now: datetime, until: datetime
    ) -> list[dict[str, Any]]:
        """推送来了：把等这张单子、眼下没人在查的几件领下来（领用期限 checking_until）。"""
        r = await self.session.execute(
            text(
                f"""update workbench_task_resolution r
                   set checking_until = :until, status = 'waiting', updated_at = now()
                   from workbench_tasks t, auth_user u
                   where t.id = r.task_id and u.id = t.owner_actor_id
                     and r.demand_id = :d and {_SUPPLY_WAITING}
                     and (r.checking_until is null or r.checking_until <= :now)
                     and u.subject = :owner
                   returning r.*, t.state as task_state, t.owner_actor_id"""
            ),
            {"d": demand_id, "owner": owner_subject, "now": now, "until": until},
        )
        return [dict(m) for m in r.mappings().all()]

    async def release_resolution_claim(self, task_id: str, until: datetime) -> None:
        """只放开自己领的那一次：期限值对得上才清（过期后别人再领的不碰）。"""
        await self.session.execute(
            text(
                """update workbench_task_resolution set checking_until = null
                   where task_id = :t and checking_until = :mine"""
            ),
            {"t": task_id, "mine": until},
        )

    async def claim_task_resolution(
        self, task_id: str, *, now: datetime, until: datetime
    ) -> dict[str, Any] | None:
        """到点查的线领一件：还在等、眼下没人在查才领得到（推送那边领着就让开）。"""
        r = await self.session.execute(
            text(
                f"""update workbench_task_resolution r
                   set checking_until = :until, status = 'waiting', updated_at = now()
                   from workbench_tasks t
                   where t.id = r.task_id and r.task_id = :t and {_SUPPLY_WAITING}
                     and (r.checking_until is null or r.checking_until <= :now)
                   returning r.*, t.state as task_state, t.owner_actor_id"""
            ),
            {"t": task_id, "now": now, "until": until},
        )
        row = r.mappings().first()
        return dict(row) if row else None
