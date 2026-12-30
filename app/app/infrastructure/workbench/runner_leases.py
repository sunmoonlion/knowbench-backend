from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.engine_observation import EnginePulse
from app.domain.workbench.engine_release import ENGINE_REVISION
from app.infrastructure.workbench.action_projection import (
    INSTRUCTION_CLEANUP,
)
from app.infrastructure.workbench.command_scope import (
    _DISPATCH_HOLD,
    _DISPATCHABLE,
    _LOOKUP_DUE,
    _LOOKUP_SOURCE,
    _READY_HOST,
    _SESSION_ROUTE,
    _lookup_parameters,
)


class RunnerLeases:
    session: AsyncSession

    async def record_runner_poll(
        self,
        instance: uuid.UUID,
        *,
        definition: str | None,
        version: str | None,
        successful: bool,
        engine: EnginePulse,
        valid_seconds: int,
    ) -> None:
        await self.session.execute(
            text("""
            INSERT INTO workbench_runner_observations
                (instance, definition, version, observed_at, valid_until, successful, connections,
                 engine_revision, engine_versions, handshake_at, rejected, unidentified)
            VALUES (:instance, :definition, :version, statement_timestamp(),
                statement_timestamp()+make_interval(secs => :ttl), :ok, :connections,
                :revision, :versions, :handshake, :rejected, :unidentified)
            ON CONFLICT (instance) DO UPDATE SET
                definition=excluded.definition, version=excluded.version,
                observed_at=excluded.observed_at, valid_until=excluded.valid_until,
                successful=excluded.successful, connections=excluded.connections,
                engine_revision=excluded.engine_revision, engine_versions=excluded.engine_versions,
                handshake_at=excluded.handshake_at, rejected=excluded.rejected, unidentified=excluded.unidentified
        """),
            dict(
                instance=instance,
                definition=definition,
                version=version,
                ttl=valid_seconds,
                ok=successful,
                connections=engine.connections,
                revision=ENGINE_REVISION,
                versions=list(engine.versions),
                handshake=engine.last_handshake,
                rejected=engine.rejected,
                unidentified=engine.unidentified,
            ),
        )
        await self.session.execute(
            text("""
            DELETE FROM workbench_runner_observations
            WHERE valid_until < statement_timestamp() - interval '1 day'
        """)
        )

    async def forget_runner(self, instance: uuid.UUID) -> None:
        await self.session.execute(
            text("""
            DELETE FROM workbench_runner_observations WHERE instance=:instance
        """),
            dict(instance=instance),
        )

    async def platform_activity(
        self, definition: str | None, version: str | None
    ) -> dict[str, Any]:
        # No lease acquisition, retry or reconciliation on the diagnostic path.
        result = await self.session.execute(
            text(f"""
            WITH pulses AS (
                SELECT observed_at, connections, successful, engine_revision, engine_versions,
                       handshake_at, rejected, unidentified,
                       valid_until > statement_timestamp() AS recent,
                       (definition=:definition AND version=:version) IS TRUE AS matches
                FROM workbench_runner_observations
            ), service AS (
                SELECT max(observed_at) AS last_report,
                       count(*) FILTER (WHERE recent AND matches AND successful) AS polling,
                       count(*) FILTER (WHERE recent AND matches AND NOT successful) AS failing,
                       count(*) FILTER (WHERE recent AND NOT matches) AS other_versions,
                       count(*) FILTER (WHERE NOT recent) AS stale,
                       sum(connections) FILTER (WHERE recent AND matches AND successful) AS connections
                FROM pulses
            ), active AS (
                SELECT * FROM pulses WHERE recent AND matches AND successful
            ), engines AS (
                SELECT max(handshake_at) AS last_handshake,
                       coalesce(sum(rejected),0) AS rejected,
                       coalesce(sum(unidentified),0) AS unidentified,
                       count(*) FILTER (WHERE engine_revision<>:revision) AS different_release,
                       count(*) FILTER (WHERE engine_revision IS NULL) AS missing_release,
                       ARRAY(SELECT DISTINCT v FROM active a,unnest(a.engine_versions) v
                             WHERE v ~ '^[0-9]{{1,6}}[.][0-9]{{1,6}}[.][0-9]{{1,6}}$'
                             ORDER BY v LIMIT 8) AS reported
                FROM active
            ), commands AS (
                SELECT count(*) FILTER (WHERE status='pending' AND dispatch_state='ready') AS waiting,
                       count(*) FILTER (WHERE status='claimed' AND dispatch_state IN ('ready','sent')) AS claimed,
                       count(*) FILTER (WHERE {_DISPATCH_HOLD}) AS needs_check,
                       min(created_at) FILTER (WHERE status='pending' AND dispatch_state='ready') AS first_wait
                FROM workbench_commands
                WHERE status IN ('pending','claimed') OR {_DISPATCH_HOLD}
            )
            SELECT statement_timestamp() AS checked_at, service.*, engines.*, waiting, claimed, needs_check,
                greatest(0, floor(extract(epoch FROM statement_timestamp()-first_wait)))::bigint AS oldest_seconds,
                (SELECT count(*) FROM workbench_sandbox_leases
                 WHERE expires_at > statement_timestamp()) AS live_leases
            FROM service CROSS JOIN engines CROSS JOIN commands
        """),
            dict(definition=definition, version=version, revision=ENGINE_REVISION),
        )
        return dict(result.mappings().one())

    async def acquire_leases(self, *, runner_id: str, ttl_seconds: int) -> list[str]:
        """给有待办命令、或有委托要人推（排队、在跑、等审批）的沙箱拿租约：没有租约、租约已过期、或本来就是这个名字的才拿得到；返回拿到的沙箱 id。哪些是本进程新拿到的，由 runner 自己记（0034）。"""
        r = await self.session.execute(
            text(
                f"""with wanted as (
                     select c.sandbox_id from workbench_commands c join workbench_sessions s
                       on s.id=c.session_id and s.sandbox_id=c.sandbox_id and s.agent_target=c.agent_target
                     where c.status = 'pending' and c.dispatch_state='ready' and c.agent_target=any(:targets)
                       and {_DISPATCHABLE}
                     union
                     -- A saved continuation can outlive the process that held the original lease.
                     select s.sandbox_id from workbench_operation_needs n
                     join workbench_sessions s on s.id=n.session_id and s.owner_actor_id=n.owner_actor_id
                     where n.state='waiting' and s.agent_target=any(:targets) and {_SESSION_ROUTE}
                     union
                     select h.sandbox_id {_LOOKUP_SOURCE}
                     where {_LOOKUP_DUE}
                       and not exists (
                         select 1 from workbench_interactions i join workbench_sessions x on x.id=i.session_id
                         where x.sandbox_id=h.sandbox_id and i.status='pending' and i.kind in ('tool_approval','question'))
                     union
                     -- 有委托要人推的沙箱：上一任 runner 死了或同名重启了，没有待办命令也要拿下来对账（0034）
                     select s.sandbox_id from workbench_tasks t join workbench_sessions s on s.id = t.session_id
                     where s.agent_target=any(:targets) and t.owner_actor_id=s.owner_actor_id
                       and {_SESSION_ROUTE} and t.state in ('RECEIVED', 'VALIDATING', 'QUEUED', 'RUNNING', 'WAITING')
                     union
                     select s.sandbox_id from workbench_attempts a
                     join workbench_tasks t on t.id=a.task_id
                     join workbench_sessions s on s.id=t.session_id
                     where s.agent_target=any(:targets) and {INSTRUCTION_CLEANUP}
                       and coalesce((a.refs->'instruction_unit'->>'retry_after')::bigint, 0) <= extract(epoch from now())
                   ), available as materialized (
                     select host.id as sandbox_id from workbench_sandboxes host
                     join wanted on wanted.sandbox_id=host.id
                     where {_READY_HOST} order by host.id for share of host skip locked
                   ), taken as (
                     insert into workbench_sandbox_leases (sandbox_id, runner_id, expires_at, acquired_at, updated_at)
                     select sandbox_id, :r, now() + make_interval(secs => :ttl), now(), now() from available
                     on conflict (sandbox_id) do update
                       set runner_id = excluded.runner_id, expires_at = excluded.expires_at,
                           generation = CASE WHEN workbench_sandbox_leases.expires_at>clock_timestamp()
                               THEN workbench_sandbox_leases.generation ELSE gen_random_uuid() END,
                           acquired_at = CASE WHEN workbench_sandbox_leases.expires_at>clock_timestamp()
                               THEN workbench_sandbox_leases.acquired_at ELSE clock_timestamp() END,
                           updated_at = clock_timestamp()
                       where workbench_sandbox_leases.runner_id = excluded.runner_id
                          or workbench_sandbox_leases.expires_at <= clock_timestamp()
                     returning sandbox_id
                   )
                   select sandbox_id from taken"""
            ),
            {
                "r": runner_id,
                "ttl": ttl_seconds,
                **_lookup_parameters(),
            },
        )
        return [str(x[0]) for x in r.all()]

    async def sandbox_generation(
        self, sandbox_id: str, *, runner_id: str, lock: bool = False
    ) -> str | None:
        # Check the deadline after any row lock wait, not just when the scan
        # starts. Hold the lock for local session changes only, never over I/O.
        return await self.session.scalar(
            text(f"""
                WITH candidate AS MATERIALIZED (
                    SELECT generation, expires_at FROM workbench_sandbox_leases
                    WHERE sandbox_id=:sandbox AND runner_id=:runner
                    AND EXISTS (SELECT 1 FROM workbench_sandboxes host WHERE host.id=:sandbox AND {_READY_HOST})
                    {"FOR SHARE" if lock else ""}
                )
                SELECT generation::text FROM candidate WHERE expires_at>clock_timestamp()
            """),
            {"sandbox": sandbox_id, "runner": runner_id},
        )

    async def sandbox_held(self, sandbox_id: str) -> bool:
        r = await self.session.execute(
            text(
                """select 1 from workbench_sandbox_leases
                   where sandbox_id = :s and expires_at > clock_timestamp()"""
            ),
            {"s": sandbox_id},
        )
        return r.first() is not None

    async def renew_leases(
        self, *, runner_id: str, ttl_seconds: int, generations: list[str] | None = None
    ) -> list[str]:
        r = await self.session.execute(
            text(
                f"""WITH held AS MATERIALIZED (
                    SELECT sandbox_id,generation,expires_at FROM workbench_sandbox_leases lease
                    WHERE runner_id=:r AND expires_at>clock_timestamp()
                    AND EXISTS (SELECT 1 FROM workbench_sandboxes host WHERE host.id=lease.sandbox_id AND {_READY_HOST})
                    AND (cast(:generations as uuid[]) IS NULL OR generation=ANY(cast(:generations as uuid[])))
                    ORDER BY sandbox_id FOR UPDATE
                )
                UPDATE workbench_sandbox_leases l
                SET expires_at=clock_timestamp()+make_interval(secs => :ttl), updated_at=clock_timestamp()
                FROM held h WHERE h.sandbox_id=l.sandbox_id AND h.generation=l.generation
                AND h.expires_at>clock_timestamp() RETURNING l.sandbox_id"""
            ),
            {"r": runner_id, "ttl": ttl_seconds, "generations": generations},
        )
        return [str(x[0]) for x in r.all()]

    async def release_leases(self, *, runner_id: str) -> None:
        # 到期而不是删除：运行身份对这张表只有 SELECT/INSERT/UPDATE（数据库策略不发 DELETE）
        await self.session.execute(
            text(
                "update workbench_sandbox_leases set expires_at = now(), updated_at = now() where runner_id = :r"
            ),
            {"r": runner_id},
        )
