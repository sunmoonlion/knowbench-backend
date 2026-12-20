"""Connection maintenance and impact checks. No public query projects key material."""

from __future__ import annotations

from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.domain.workbench.bounded_turn import BOUNDED_TURNS
from app.domain.workbench.errors import (
    NotFound,
    RelayIdentityBusy,
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.model_connections import (
    CreateConnection,
    EditConnection,
    Revision,
    State,
    decode_position,
    encode_position,
)
from app.domain.workbench.states import TASK_TERMINAL

FIELDS = """id,connection_id,revision,updated_at,sandbox_id,provider,hint,status,
         base_url,connection_name,model_names,created_at,revoked_at"""
IMPACT = """
 WITH mine AS (
    SELECT id FROM workbench_sandboxes WHERE owner_actor_id=:o
      AND model_credential_id=:id AND status<>'deleted'
 ), plans AS (
    SELECT t.id FROM workbench_tasks t
    LEFT JOIN workbench_sessions s ON s.id=t.session_id
     WHERE t.owner_actor_id=:o AND t.state<>ALL(:finished)
       AND (s.sandbox_id IN (SELECT id FROM mine) OR
         (t.pack_source='formal-expert' AND jsonb_path_exists(
           t.pack_snapshot,'$.task_models.*.credential_id ? (@ == $cid)',
           jsonb_build_object('cid',CAST(CAST(:id AS uuid) AS text)))) OR
         (t.pack_source='formal-test' AND jsonb_path_exists(
           t.pack_snapshot,'$.models.roles.*.credential_id ? (@ == $cid)',
           jsonb_build_object('cid',CAST(CAST(:id AS uuid) AS text)))) OR
         (t.pack_source =ANY(CAST(:instructions AS text[])) AND
           t.pack_snapshot->'quote'->>'credential_id'=CAST(CAST(:id AS uuid) AS text)) OR
         jsonb_path_exists(t.execution_policy, '$.**.credential_id ? (@ == $cid)',
             jsonb_build_object('cid',CAST(CAST(:id AS uuid) AS text))) OR
         EXISTS(SELECT FROM workbench_attempts a WHERE a.task_id=t.id AND
           jsonb_path_exists(a.refs, '$.**.credential_id ? (@ == $cid)',
             jsonb_build_object('cid',CAST(CAST(:id AS uuid) AS text)))))
 ), pins AS (
   SELECT item.key AS role FROM workbench_user_prefs p
    CROSS JOIN LATERAL jsonb_each(p.role_bindings) item
    WHERE p.owner_actor_id=:o AND item.value->>'credential_id'=CAST(CAST(:id AS uuid) AS text)
   UNION
   SELECT 'reviewer' FROM workbench_user_prefs WHERE owner_actor_id=:o
     AND reviewer->>'credential_id'=CAST(CAST(:id AS uuid) AS text)
 )
 SELECT ARRAY(SELECT role FROM pins ORDER BY role) AS roles,
        ARRAY(SELECT id FROM mine ORDER BY id) AS sandboxes,
        ARRAY(SELECT id FROM plans ORDER BY id) AS tasks,
        ARRAY(SELECT r.run_id FROM workbench_test_runs r
         JOIN auth_user u ON u.subject=r.owner_subject
         WHERE u.id=:o AND r.caller='knowlab' AND r.status IN ('accepted','running','waiting')
          AND jsonb_path_exists(r.request, '$.execution.models.roles.*.credential_id ? (@ == $cid)',
            jsonb_build_object('cid',CAST(CAST(:id AS uuid) AS text)))
         ORDER BY r.run_id) AS trials
"""


async def lock_model_identity(db: AsyncConnection | AsyncSession, owner: str) -> None:
    # A provisioner can commit between reading a key and mounting it remotely.
    # Its guard and credential edits must exclude one another across those commits.
    if not await db.scalar(
        text("select pg_try_advisory_xact_lock(hashtextextended(:owner, 43))"),
        {"owner": owner},
    ):
        raise RelayIdentityBusy("Check the current model connection and sandbox status")


class ModelConnections:
    session: AsyncSession

    async def list_credentials(self, owner_actor_id: str) -> list[dict[str, Any]]:
        # Execution and preferences check the entire set of current references.
        result = await self.session.execute(
            text(f"""
           SELECT {FIELDS} FROM workbench_credentials
            WHERE owner_actor_id=:o AND NOT replaced ORDER BY updated_at DESC,connection_id DESC
        """),
            dict(o=owner_actor_id),
        )
        return [dict(r) for r in result.mappings()]

    async def connection_page(
        self,
        owner: str,
        *,
        provider: str | None = None,
        status: State | None = None,
        cursor: str | None = None,
        limit: int = 15,
    ):
        args: dict[str, Any] = dict(
            o=owner, provider=provider, status=status, limit=limit + 1
        )
        filters = ["owner_actor_id=:o", "NOT replaced"]
        if provider:
            filters.append("provider=:provider")
        if status:
            filters.append("status=:status")
        if cursor:
            args["when"], args["cursor"] = decode_position(cursor)
            filters.append("(updated_at,connection_id)<(:when,:cursor)")
        rows = (
            (
                await self.session.execute(
                    text(f"""
             SELECT {FIELDS} FROM workbench_credentials WHERE {" AND ".join(filters)}
             ORDER BY updated_at DESC,connection_id DESC LIMIT :limit
        """),
                    args,
                )
            )
            .mappings()
            .all()
        )
        active = await self.session.scalar(
            text("""
            SELECT EXISTS(SELECT FROM workbench_credentials WHERE owner_actor_id=:o AND status='active' AND NOT replaced)
        """),
            args,
        )
        return dict(
            credentials=[dict(r) for r in rows[:limit]],
            has_active=active,
            cursor=encode_position(
                rows[limit - 1]["updated_at"], rows[limit - 1]["connection_id"]
            )
            if len(rows) > limit
            else None,
        )

    async def connection_impact(
        self, owner: str, key: UUID, *, lock: bool = False
    ) -> dict[str, Any]:
        args = dict(
            o=owner,
            id=key,
            instructions=list(BOUNDED_TURNS),
            finished=[str(v) for v in TASK_TERMINAL],
        )
        current = (
            (
                await self.session.execute(
                    text(f"""
            SELECT {FIELDS} FROM workbench_credentials WHERE id=:id AND owner_actor_id=:o
              AND NOT replaced AND status IN ('active','unverified') {"FOR UPDATE" if lock else ""}
        """),
                    args,
                )
            )
            .mappings()
            .one_or_none()
        )
        if not current:
            raise NotFound("Unknown model connection")
        affected = (await self.session.execute(text(IMPACT), args)).mappings().one()
        facts: dict[str, Any] = dict(
            id=key, revision=current["revision"], **dict(affected)
        )
        facts["basis"] = sha256(repr(facts).encode()).hexdigest()
        return dict(connection=dict(current), **facts)

    async def connection_receipt(self, owner: str, operation: UUID):
        result = (
            (
                await self.session.execute(
                    text("""
          SELECT h.operation,h.action,h.credential_id AS id,c.connection_id,h.revision,h.at
            FROM workbench_connection_changes h JOIN workbench_credentials c ON c.id=h.credential_id
            WHERE h.owner_actor_id=:o AND h.operation=:op
        """),
                    dict(o=owner, op=operation),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not result:
            raise NotFound("Connection change unavailable")
        return dict(result)

    async def change_connection(
        self,
        owner: str,
        cmd: CreateConnection | EditConnection | Revision,
        *,
        key: UUID | None = None,
        cipher=None,
    ):
        await lock_model_identity(self.session, owner)
        args: dict[str, Any] = dict(o=owner, op=cmd.operation)
        if await self.session.scalar(
            text("""
           SELECT 1 FROM workbench_connection_changes WHERE owner_actor_id=:o AND operation=:op
        """),
            args,
        ):
            raise StaleStateVersion("Check the original operation")
        old = None
        if isinstance(cmd, Revision):
            if not key:
                raise NotFound("Unknown model connection")
            view = await self.connection_impact(owner, key, lock=True)
            if view["revision"] != cmd.revision or view["basis"] != cmd.basis:
                raise StaleStateVersion("Check the current connection and its usage")
            old = view["connection"]
        elif key is not None:
            raise WorkbenchError("Invalid credential change")
        action = "revoke"
        revision = 1 if old is None else old["revision"] + 1
        args.update(id=key, revision=revision, changed=False)
        if isinstance(cmd, (CreateConnection, EditConnection)):
            action = "update" if old else "create"
            if cmd.sandbox_id and not await self.session.scalar(
                text("""
              SELECT id FROM workbench_sandboxes WHERE owner_actor_id=:o AND id=:sid
                 AND status<>'deleted' FOR SHARE
            """),
                dict(o=owner, sid=cmd.sandbox_id),
            ):
                raise NotFound("Sandbox unavailable")
            target = (
                not old
                or old["status"] != "active"
                or (old["base_url"], old["provider"], old["sandbox_id"])
                != (cmd.base_url, cmd.provider, cmd.sandbox_id)
            )
            secret = cmd.api_key.get_secret_value() if cmd.api_key else None
            if target and not secret:
                raise WorkbenchError("A new key is required for a new recipient")
            args.update(
                name=cmd.connection_name,
                models=cmd.model_names,
                p=cmd.provider,
                url=cmd.base_url,
                sandbox=cmd.sandbox_id,
                changed=bool(secret),
            )
            if secret:
                if cipher is None:
                    raise WorkbenchError("Model key storage is unavailable")
                if old and target:
                    current = await self.session.scalar(
                        text("""
                        SELECT ciphertext FROM workbench_credentials WHERE id=:id AND owner_actor_id=:o
                    """),
                        args,
                    )
                    if current and cipher.decrypt(current.encode()) == secret.encode():
                        raise WorkbenchError(
                            "A recipient change requires a separate key"
                        )
                # A credential ID is immutable across replacement. Existing grants,
                # pending work and sandbox mounts must never acquire the new secret.
                new_id = uuid4()
                if old:
                    await self.session.execute(
                        text("""
                      UPDATE workbench_credentials SET replaced=true,status='revoked',
                              ciphertext='',revoked_at=clock_timestamp(),updated_at=clock_timestamp()
                       WHERE id=:id AND owner_actor_id=:o
                    """),
                        args,
                    )
                args.update(
                    id=new_id,
                    connection=old["connection_id"] if old else new_id,
                    ct=cipher.encrypt(secret.encode()).decode(),
                    hint=secret[-4:],
                )
                await self.session.execute(
                    text("""
                   INSERT INTO workbench_credentials(id,connection_id,owner_actor_id,sandbox_id,
                      provider,ciphertext,hint,status,base_url,connection_name,model_names,revision,updated_at)
                    VALUES(:id,:connection,:o,:sandbox,:p,:ct,:hint,'active',:url,:name,:models,:revision,clock_timestamp())
                """),
                    args,
                )
                del args["ct"]
            else:
                await self.session.execute(
                    text("""
                    UPDATE workbench_credentials SET revision=:revision,updated_at=clock_timestamp(),
                           connection_name=:name,model_names=:models
                     WHERE id=:id AND owner_actor_id=:o
                """),
                    args,
                )
        else:
            await self.session.execute(
                text("""
                UPDATE workbench_credentials SET revision=:revision,updated_at=clock_timestamp(),
                      status='revoked',revoked_at=clock_timestamp(),ciphertext=''
                 WHERE id=:id AND owner_actor_id=:o
            """),
                args,
            )
        await self.session.execute(
            text("""
            INSERT INTO workbench_connection_changes(owner_actor_id,operation,credential_id,
                revision,action,provider,base_url,sandbox_id,model_names,replaced_key)
              SELECT :o,:op,id,revision,:action,provider,base_url,sandbox_id,model_names,:changed
               FROM workbench_credentials WHERE id=:id AND owner_actor_id=:o
        """),
            dict(**args, action=action),
        )
        return await self.connection_receipt(owner, cmd.operation)
