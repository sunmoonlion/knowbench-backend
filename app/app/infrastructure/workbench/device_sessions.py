from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.domain.workbench.errors import (
    MachineStillConnected,
    NotFound,
    RelayIdentityBusy,
)
from app.infrastructure.workbench.model_connections import (
    lock_model_identity,
)
from app.infrastructure.workbench.transaction_support import _j


class DeviceSessions:
    session: AsyncSession
    _expire_uncollected_approvals: Callable[..., Awaitable[None]]
    get_environment: Callable[..., Awaitable[dict[str, Any]]]

    async def register_environment(
        self,
        *,
        owner_actor_id: str,
        name: str,
        agent_version: str | None,
        codex_version: str | None,
        roots: list[str],
        ceiling: dict,
        device_id: str | None = None,
        host: str | None = None,
        os: str | None = None,
    ) -> str:
        env_id = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_environments (id, owner_actor_id, name, agent_version, codex_version, roots, ceiling, status, last_seen_at,
                      device_id, host, os, first_host)
                    values (:id, :owner, :name, :av, :cv, cast(:roots as jsonb), cast(:ceiling as jsonb), 'online', now(), :dev, :host, :os, :host)"""),
            {
                "id": env_id,
                "owner": owner_actor_id,
                "name": name,
                "av": agent_version,
                "cv": codex_version,
                "roots": _j(roots),
                "ceiling": _j(ceiling),
                "dev": device_id,
                "host": host,
                "os": os,
            },
        )
        return env_id

    async def list_environments(self, *, owner_actor_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select * from workbench_environments where owner_actor_id = :o"
                " and status <> 'removed' order by created_at"
            ),
            {"o": owner_actor_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def remove_environment(
        self, environment_id: str, *, owner_actor_id: str
    ) -> None:
        """移除没连着的电脑（账 179）：不删行（会话、项目还引用它），记成 removed、列表里不再出现；
        同一台电脑再连上来会按名字或设备编号认领回去。连着的不许移除。"""
        env = await self.get_environment(
            environment_id, owner_actor_id=owner_actor_id, for_update=True
        )
        if env.get("status") == "removed":
            raise NotFound("environment not found", environment_id=environment_id)
        if env.get("status") == "online":
            raise MachineStillConnected(
                "this computer is connected now", environment_id=environment_id
            )
        await self.session.execute(
            text(
                "update workbench_environments set status = 'removed', updated_at = now()"
                " where id = :id and owner_actor_id = :o"
            ),
            {"id": environment_id, "o": owner_actor_id},
        )

    async def report_environment(
        self,
        *,
        owner_actor_id: str,
        name: str,
        agent_version: str | None,
        codex_version: str | None,
        roots: list[str],
        ceiling: dict,
        device_id: str | None = None,
        host: str | None = None,
        os: str | None = None,
    ) -> str:
        row = None
        if device_id:
            r = await self.session.execute(
                text(
                    """select id from workbench_environments where owner_actor_id = :o and device_id = :d
                       limit 1 for update"""
                ),
                {"o": owner_actor_id, "d": device_id},
            )
            row = r.first()
        if row is None:
            # A display name or host is not a device identity. An unnumbered
            # registration can only be upgraded before it has any work attached.
            r = await self.session.execute(
                text(
                    """select id from workbench_environments
                       where owner_actor_id = :o and name = :n and device_id is null
                         and not exists (select 1 from workbench_projects p
                                         where p.environment_id=workbench_environments.id)
                         and not exists (select 1 from workbench_sessions s
                                         where s.environment_id=workbench_environments.id)
                       order by created_at limit 1 for update"""
                ),
                {"o": owner_actor_id, "n": name},
            )
            row = r.first()
            if row is not None:
                # Fresh snapshot after taking the lock, including a project bound
                # by a transaction we just waited for.
                attached = await self.session.scalar(
                    text(
                        """select exists(select 1 from workbench_projects where environment_id=:env)
                               or exists(select 1 from workbench_sessions where environment_id=:env)"""
                    ),
                    {"env": row[0]},
                )
                if attached:
                    row = None
        if row is None:
            return await self.register_environment(
                owner_actor_id=owner_actor_id,
                name=name,
                agent_version=agent_version,
                codex_version=codex_version,
                roots=roots,
                ceiling=ceiling,
                device_id=device_id,
                host=host,
                os=os,
            )
        await self.session.execute(
            text(
                """update workbench_environments set name = :n, agent_version = :av, codex_version = :cv,
                     roots = cast(:roots as jsonb), ceiling = cast(:ceiling as jsonb),
                     device_id = coalesce(:dev, device_id), host = coalesce(:host, host), os = coalesce(:os, os),
                     first_host = coalesce(first_host, :host),
                     status = 'online', last_seen_at = now(), updated_at = now() where id = :id"""
            ),
            {
                "id": row[0],
                "n": name,
                "av": agent_version,
                "cv": codex_version,
                "roots": _j(roots),
                "ceiling": _j(ceiling),
                "dev": device_id,
                "host": host,
                "os": os,
            },
        )
        return str(row[0])

    async def assigned_environment(self, owner_actor_id: str) -> dict[str, Any] | None:
        # 有设备编号的优先；没有编号的（0.5.1 前配的，或会合点还没转编号）也算配给这个账号的那份，
        # 不然「现在的状态」会对在线的电脑说「还没有颁发令牌」（账 178）
        r = await self.session.execute(
            text(
                """select * from workbench_environments where owner_actor_id = :o
                   and status <> 'removed'
                   order by (device_id is not null) desc, last_seen_at desc nulls last, created_at desc
                   limit 1"""
            ),
            {"o": owner_actor_id},
        )
        m = r.mappings().first()
        return dict(m) if m else None

    async def set_environments_offline(
        self, owner_actor_id: str, *, except_id: str | None = None
    ) -> int:
        # last_seen_at 不动：它记的是最后一次在线的时刻
        r = await self.session.execute(
            text(
                """update workbench_environments set status = 'offline', updated_at = now()
                   where owner_actor_id = :o and status = 'online'
                     and (cast(:x as uuid) is null or id <> cast(:x as uuid)) returning id"""
            ),
            {"o": owner_actor_id, "x": except_id},
        )
        return len(r.all())

    async def list_relay_identities(self) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select owner_actor_id, relay_user from workbench_relay_identities order by created_at"
            )
        )
        return [dict(m) for m in r.mappings().all()]

    async def enroll_operator_sandbox(
        self,
        *,
        owner_actor_id: str,
        app_server_url: str,
        token_ref: str,
        codex_version: str | None,
    ) -> tuple[str, bool]:
        # The operator already locked the verified account in this transaction.
        # A prospect identified by URL alone cannot replace a provisioned binding.
        key = dict(owner=owner_actor_id, url=app_server_url)
        current = (
            await self.session.execute(
                text("""SELECT id,operator_registered,provisioned
            FROM workbench_sandboxes WHERE owner_actor_id=:owner AND app_server_url=:url AND status<>'deleted'
            ORDER BY (operator_registered OR provisioned) DESC,created_at,id LIMIT 1 FOR UPDATE"""),
                key,
            )
        ).first()
        if current is None:
            sid = await self.register_sandbox(
                owner_actor_id=owner_actor_id,
                app_server_url=app_server_url,
                token_ref=token_ref,
                codex_version=codex_version,
            )
            return sid, False
        if not current.operator_registered and not current.provisioned:
            await self.session.execute(
                text("""UPDATE workbench_sandboxes SET operator_registered=true,
                token_ref=:ref,codex_version=:cv WHERE id=:id AND owner_actor_id=:owner
                AND app_server_url=:url AND NOT provisioned AND NOT operator_registered AND status<>'deleted'"""),
                dict(**key, id=current.id, ref=token_ref, cv=codex_version),
            )
        return str(current.id), True

    async def register_sandbox(
        self,
        *,
        owner_actor_id: str,
        app_server_url: str,
        token_ref: str,
        codex_version: str | None,
    ) -> str:
        sb_id = str(uuid.uuid4())
        await self.session.execute(
            text("""insert into workbench_sandboxes (id, owner_actor_id, app_server_url, token_ref, codex_version, status, operator_registered)
                    values (:id, :owner, :url, :ref, :cv, 'registered', true)"""),
            {
                "id": sb_id,
                "owner": owner_actor_id,
                "url": app_server_url,
                "ref": token_ref,
                "cv": codex_version,
            },
        )
        return sb_id

    async def list_sandboxes(self, *, owner_actor_id: str) -> list[dict[str, Any]]:
        r = await self.session.execute(
            text(
                "select * from workbench_sandboxes where owner_actor_id = :o order by created_at"
            ),
            {"o": owner_actor_id},
        )
        return [dict(m) for m in r.mappings().all()]

    async def current_sandbox(
        self, owner_actor_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        """这个人现在用的沙箱：按需拉起的优先，其次是最近登记的；回收了的不算。"""
        r = await self.session.execute(
            text(
                """select * from workbench_sandboxes where owner_actor_id = :o and status <> 'deleted' and (provisioned or operator_registered)
                   order by provisioned desc, updated_at desc, created_at desc limit 1"""
                + (" for update" if for_update else "")
            ),
            {"o": owner_actor_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def lock_active_credential(
        self, owner_actor_id: str, credential_id: str
    ) -> bool:
        value = await self.session.scalar(
            text(
                "select id from workbench_credentials where owner_actor_id = :owner and id = :id and status = 'active' for share"
            ),
            {"owner": owner_actor_id, "id": credential_id},
        )
        return value is not None

    # ---------- relay identity (0004 动态登记) ----------
    @asynccontextmanager
    async def relay_identity_operation(
        self, owner_actor_id: str, *, limit_new_sandboxes: bool = False
    ):
        # Separate connection: identity records must commit before external side effects,
        # while the operation lock survives those commits. Transaction end releases the
        # advisory lock even on cancellation; no session lock can leak into the pool.
        engine = self.session.bind
        if not isinstance(engine, AsyncEngine):
            raise RuntimeError("identity operation requires an engine-bound session")
        async with engine.begin() as guard:
            await lock_model_identity(guard, owner_actor_id)
            if limit_new_sandboxes:
                # Existing owners can update independently. New allocations hold the
                # shared guard until the provisioned row commits, including the
                # external request. Avoid blocking other pool users while waiting.
                admitted = await guard.scalar(
                    text("""SELECT CASE WHEN EXISTS (
                        SELECT 1 FROM workbench_sandboxes
                        WHERE owner_actor_id = :owner AND provisioned AND status <> 'deleted'
                    ) THEN true ELSE pg_try_advisory_xact_lock(
                        hashtextextended('workbench-sandbox-capacity', 0)) END"""),
                    {"owner": owner_actor_id},
                )
                if not admitted:
                    raise RelayIdentityBusy(
                        "A sandbox allocation is in progress; retry"
                    )
            yield

    async def get_relay_identity(self, owner_actor_id: str) -> dict[str, Any] | None:
        r = await self.session.execute(
            text("select * from workbench_relay_identities where owner_actor_id = :o"),
            {"o": owner_actor_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None

    async def put_relay_identity(
        self,
        owner_actor_id: str,
        *,
        relay_user: str,
        agent_token_ciphertext: str,
        sandbox_token_ciphertext: str,
    ) -> None:
        await self.session.execute(
            text(
                """insert into workbench_relay_identities (owner_actor_id, relay_user, agent_token_ciphertext, sandbox_token_ciphertext)
                   values (:o, :u, :a, :s)
                   on conflict (owner_actor_id) do update set agent_token_ciphertext = excluded.agent_token_ciphertext,
                     sandbox_token_ciphertext = excluded.sandbox_token_ciphertext,
                     registered_at = null"""
            ),
            {
                "o": owner_actor_id,
                "u": relay_user,
                "a": agent_token_ciphertext,
                "s": sandbox_token_ciphertext,
            },
        )
        await self._expire_uncollected_approvals(owner_actor_id)

    async def mark_relay_registered(self, owner_actor_id: str) -> None:
        await self.session.execute(
            text(
                "update workbench_relay_identities set registered_at = now() where owner_actor_id = :o"
            ),
            {"o": owner_actor_id},
        )

    async def count_live_provisioned_sandboxes(self) -> int:
        """F-SBX-08：按需拉起、且没回收的沙箱数（全体用户）。"""
        r = await self.session.execute(
            text(
                "select count(*) from workbench_sandboxes where provisioned = true and status <> 'deleted'"
            )
        )
        return int(r.scalar_one())

    async def has_live_provisioned_sandbox(self, owner_actor_id: str) -> bool:
        r = await self.session.execute(
            text(
                "select 1 from workbench_sandboxes where owner_actor_id = :o and provisioned = true and status <> 'deleted' limit 1"
            ),
            {"o": owner_actor_id},
        )
        return r.first() is not None

    async def _retire_sandbox_channel(self, sandbox_id: str) -> None:
        # The sandbox id survives replacement. Expire the lease in the same
        # transaction so a live client cannot carry commands to the old host.
        await self.session.execute(
            text("""UPDATE workbench_sandbox_leases
                    SET expires_at=clock_timestamp(), updated_at=clock_timestamp()
                    WHERE sandbox_id=:sb AND expires_at>clock_timestamp()"""),
            {"sb": sandbox_id},
        )

    async def upsert_provisioned_sandbox(
        self,
        *,
        owner_actor_id: str,
        app_server_url: str,
        token_ref: str,
        codex_version: str | None,
        relay_user: str,
        status: str,
        model_credential_id: str | None = None,
    ) -> str:
        r = await self.session.execute(
            text(
                """SELECT id, app_server_url, token_ref, codex_version, model_credential_id,
                          relay_user, status FROM workbench_sandboxes
                    WHERE owner_actor_id=:o AND provisioned ORDER BY created_at LIMIT 1 FOR UPDATE"""
            ),
            {"o": owner_actor_id},
        )
        row = r.mappings().first()
        if row:
            sb_id = str(row["id"])
            if (
                status != "ready"
                or row["status"] != "ready"
                or row["app_server_url"] != app_server_url
                or row["token_ref"] != token_ref
                or row["codex_version"] != codex_version
                or row["relay_user"] != relay_user
                or str(row["model_credential_id"]) != str(model_credential_id)
            ):
                await self._retire_sandbox_channel(sb_id)
            await self.session.execute(
                text(
                    """update workbench_sandboxes set app_server_url = :url, token_ref = :ref, codex_version = :cv,
                       model_credential_id = :cred, relay_user = :ru, status = :st, provision_revision = gen_random_uuid(), updated_at = now() where id = :id"""
                ),
                {
                    "url": app_server_url,
                    "ref": token_ref,
                    "cv": codex_version,
                    "ru": relay_user,
                    "st": status,
                    "cred": model_credential_id,
                    "id": sb_id,
                },
            )
            return sb_id
        sb_id = str(uuid.uuid4())
        await self.session.execute(
            text(
                """insert into workbench_sandboxes (id, owner_actor_id, app_server_url, token_ref, codex_version, status, relay_user, provisioned, model_credential_id)
                   values (:id, :o, :url, :ref, :cv, :st, :ru, true, :cred)"""
            ),
            {
                "id": sb_id,
                "cred": model_credential_id,
                "o": owner_actor_id,
                "url": app_server_url,
                "ref": token_ref,
                "cv": codex_version,
                "st": status,
                "ru": relay_user,
            },
        )
        return sb_id

    async def set_sandbox_status(
        self,
        sandbox_id: str,
        status: str,
        *,
        revision: str,
        previous: str | None = None,
    ) -> None:
        changed = await self.session.scalar(
            text(
                "update workbench_sandboxes set status = :s, updated_at = now() where id = :id "
                "and provision_revision = :revision and (cast(:previous as text) is null or status=:previous) "
                "and status<>:s returning id"
            ),
            {"s": status, "id": sandbox_id, "revision": revision, "previous": previous},
        )
        if changed:
            await self._retire_sandbox_channel(sandbox_id)

    async def instruction_credential(self, owner, credential_id, sandbox_id):
        row = await self.session.execute(
            text("""
            SELECT id, provider, base_url, model_names, revision, ciphertext FROM workbench_credentials
            WHERE id=:id AND owner_actor_id=:owner AND status='active'
              AND (sandbox_id IS NULL OR sandbox_id=:sandbox) FOR SHARE
            """),
            {"id": credential_id, "owner": owner, "sandbox": sandbox_id},
        )
        credential = row.mappings().first()
        return dict(credential) if credential else None

    async def model_request_credential(
        self, owner: str, credential_id: str
    ) -> dict[str, Any] | None:
        # Lock against revocation until the request claim commits. Model secrets
        # stay in the sandbox and are never needed for a metering decision.
        result = await self.session.execute(
            text("""select id, provider, sandbox_id, base_url, model_names, revision from workbench_credentials
                    where owner_actor_id=:owner and status='active'
                    and id=cast(:cid as uuid) for share"""),
            {"owner": owner, "cid": credential_id},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def active_credential(
        self, owner_actor_id: str, *, credential_id: str
    ) -> dict[str, Any] | None:
        r = await self.session.execute(
            text(
                """select id, provider, ciphertext, hint, base_url, sandbox_id,model_names from workbench_credentials
                   where owner_actor_id = :o and status = 'active'
                     and id=cast(:cid as uuid) FOR SHARE"""
            ),
            {"o": owner_actor_id, "cid": credential_id},
        )
        row = r.mappings().first()
        return dict(row) if row else None
