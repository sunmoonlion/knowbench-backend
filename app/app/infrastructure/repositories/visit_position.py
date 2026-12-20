"""Read the exact location selected by the owner. Never start or answer work."""

import re
from contextlib import nullcontext
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.center_followup import Followup
from app.application.dto.topic_contract import Kind
from app.application.dto.visit_snapshot import Snapshot, Visitor, selected
from app.application.errors.exceptions import NotFoundError
from app.application.workbench.commission_view import visible
from app.domain.security import Principal
from app.domain.workbench.packs import FIND_EXPERT
from app.infrastructure.repositories.subscription_index import project_duty
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.workbench.owner_visibility import (
    ACTIONABLE,
    hidden_session,
    hidden_task,
    owner_wait,
)
from app.infrastructure.workbench.repository import WorkbenchRepository

ID = r"[0-9a-fA-F-]{36}"
PAGES = (
    rf"workbench(?:/(?:projects(?:/{ID}(?:/c/{ID}|/expert/new)?)?|chat/{ID}"
    r"|settings(?:/(?:cloud|computer|preferences|connections|skills))?"
    r"|methods|memory|machines|expert|agents))?"
)
SELECTORS = {
    "mode",
    "project",
    "ref",
    "interaction",
    "commission",
    "report",
    "resource",
    "from",
    "formalMatch",
    "methodId",
    "methodVersion",
    "methodDigest",
    "duty",
    "tab",
    "connection",
}


def _position(page: str, selectors: dict[str, str]) -> dict[str, UUID]:
    if not re.fullmatch(PAGES, page):
        raise NotFoundError()
    parts = page.split("/")
    chosen = set(selectors)
    # These three values identify a requested version only. Matching still
    # checks the current catalog and the actor when the user chooses to send.
    method = {"methodId", "methodVersion", "methodDigest"}
    if chosen & method:
        if not method <= chosen or not (
            (
                page == "workbench"
                and selectors.get("mode") == "expert"
                and "ref" not in chosen
            )
            or parts[-2:] == ["expert", "new"]
        ):
            raise NotFoundError()
        if (
            not re.fullmatch(
                r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
                selectors["methodId"],
            )
            or not re.fullmatch(r"[1-9][0-9]{0,15}", selectors["methodVersion"])
            or int(selectors["methodVersion"]) > 9007199254740991
            or not re.fullmatch("sha256:[0-9a-f]{64}", selectors["methodDigest"])
        ):
            raise NotFoundError()
        chosen -= method
    fields: dict[str, str] = {}
    if page == "workbench/agents":
        tab = selectors.get("tab", "external" if "connection" in chosen else "mine")
        if not chosen <= {"connection", "tab"} or tab not in (
            "mine",
            "external",
            "collaboration",
        ):
            raise NotFoundError()
        if "connection" in chosen:
            if tab != "external":
                raise NotFoundError()
            fields["connection"] = selectors["connection"]
    elif page == "workbench":
        if chosen == {"report"}:
            fields["report"] = selectors["report"]
        elif chosen == {"ref"}:
            # Return from the library after an upload.
            fields["task"] = selectors["ref"]
        elif chosen <= {"project", "mode"}:
            if selectors.get("mode", "chat") not in ("chat", "work", "expert"):
                raise NotFoundError()
            if "project" in selectors:
                fields["project"] = selectors["project"]
        else:
            raise NotFoundError()
    else:
        if len(parts) >= 3 and parts[1] == "projects":
            fields["project"] = parts[2]
        if len(parts) == 3 and "project" in fields and chosen == {"duty"}:
            fields["duty"] = selectors["duty"]
        elif parts[-2] in ("chat", "c"):
            fields["thread"] = parts[-1]
            if chosen == {"interaction"}:
                fields["interaction"] = selectors["interaction"]
            elif parts[-2] == "c" and chosen in (
                {"commission"},
                {"commission", "resource"},
                {"commission", "report"},
            ):
                fields.update(selectors)
            elif chosen:
                raise NotFoundError()
        elif chosen:
            if parts[-2:] != ["expert", "new"] or not chosen <= {"from", "formalMatch"}:
                raise NotFoundError()
            if "from" in chosen:
                fields["source"] = selectors["from"]
            if "formalMatch" in chosen:
                fields["task"] = selectors["formalMatch"]
    try:
        return {key: UUID(value) for key, value in fields.items()}
    except ValueError:
        raise NotFoundError() from None


async def inspect_position(
    p: Principal | Visitor, page: str, selectors: dict[str, str]
) -> Snapshot:
    ids = _position(page, selectors)
    if not ids:
        return Snapshot("home")
    if ids.keys() == {"report"}:
        async with get_postgres().session_factory() as db:
            revision = await db.scalar(
                text("""
                SELECT revision FROM runtime_issue WHERE id=:report AND owner_id=:owner
            """),
                dict(ids, owner=p.actor_id),
            )
            if revision is None:
                raise NotFoundError()
            return Snapshot(str(revision))
    if "commission" in ids:
        if not p.actor_id:
            raise NotFoundError()
        async with get_postgres().session_factory() as db:
            rows = await visible(
                WorkbenchRepository(db), str(p.actor_id), str(ids["project"])
            )
            item = next(
                (c for c in rows if c.id == str(ids["commission"]) and c.verified), None
            )
            if not item:
                raise NotFoundError()
            # The route identifies the commission. A resource or report pins a
            # specific member even when the commission has since moved on.
            if "resource" in ids:
                task = await db.scalar(
                    text("""
                    SELECT task_id FROM workbench_resource_returns
                    WHERE reference=:resource AND actor_id=:owner
                    AND project_id=:project AND session_id=:thread
                    AND commission_id=:commission AND expires_at>statement_timestamp()
                """),
                    dict(ids, owner=p.actor_id),
                )
            elif "report" in ids:
                task = await db.scalar(
                    text("""
                    SELECT task_id FROM runtime_issue WHERE id=:report AND owner_id=:owner
                """),
                    dict(ids, owner=p.actor_id),
                )
            else:
                task = item.current["id"]
            if not any(
                str(t["id"]) == str(task) and str(t["session_id"]) == str(ids["thread"])
                for t in item.tasks
            ):
                raise NotFoundError()
            ids["task"] = UUID(str(task))
            return await _inspect(p, ids, selectors, standalone=False, session=db)
    return await _inspect(p, ids, selectors, standalone=False)


async def check_followup(
    p: Visitor, kind: Kind, key: UUID, *, db: AsyncSession | None = None
) -> Followup:
    current = await linked_position(p, kind, key, session=db)
    if not current.item or current.item.kind != kind or current.item.key != key:
        raise NotFoundError()
    return Followup(
        kind=kind, key=key, revision=sha256(current.revision.encode()).hexdigest()
    )


async def linked_position(
    p: Visitor, kind: Kind, key: UUID, *, session: AsyncSession | None = None
) -> Snapshot:
    """Use the saved object id only. Reapply all current owner and visibility checks."""
    field = {
        "conversation": "thread",
        "duty": "duty",
        "project": "project",
        "interaction": "interaction",
        "task": "task",
        "connection": "connection",
    }.get(kind)
    if not field:
        raise NotFoundError()
    return await _inspect(p, {field: key}, {}, standalone=True, session=session)


async def _inspect(
    p: Principal | Visitor,
    ids: dict[str, UUID],
    selectors: dict[str, str],
    *,
    standalone: bool,
    session: AsyncSession | None = None,
) -> Snapshot:
    if "duty" in ids:
        if not p.actor_id:
            raise NotFoundError()
        async with (
            nullcontext(session)
            if session is not None
            else get_postgres().session_factory()
        ) as db:
            duty = await project_duty(db, p.actor_id, ids.get("project"), ids["duty"])
        if duty is None:
            raise NotFoundError()
        return selected(duty.revision, "duty", ids["duty"], duty.name)
    if "connection" in ids:
        query = """SELECT revision, name FROM workbench_capability_assets
           WHERE id=:connection AND owner_actor_id=:owner AND kind='connection'
           AND detail#>>'{oauth,protocol}'='a2a'"""
    elif not ids.keys() & {"thread", "task", "source", "interaction"}:
        query = """SELECT updated_at, title FROM workbench_projects
            WHERE id=:project AND owner_actor_id=:owner AND purpose='user'"""
    else:
        conditions = [
            "s.owner_actor_id=:owner",
            f"NOT {hidden_session('s')}",
            """(s.project_id IS NULL OR EXISTS (
                SELECT FROM workbench_projects p WHERE p.id=s.project_id
                AND p.owner_actor_id=:owner AND p.purpose='user'))""",
        ]
        if "source" in ids:
            conditions.append(f"""EXISTS (SELECT FROM workbench_sessions src
                JOIN workbench_projects target ON target.id=:project
                WHERE src.id=:source AND src.owner_actor_id=:owner AND src.kind IN ('chat','work')
                AND (src.project_id IS NULL OR src.project_id=target.id)
                AND src.archived_at IS NULL AND NOT {hidden_session("src")}
                AND target.owner_actor_id=:owner AND target.purpose='user' AND target.archived_at IS NULL)""")
        if "source" in ids and "task" not in ids:
            conditions.append("s.id=:source")
        elif "project" in ids:
            conditions.append("s.project_id=:project")
        elif "thread" in ids and not standalone:
            conditions.append("s.project_id IS NULL")
        if "thread" in ids:
            conditions.append("s.id=:thread")
        joins = ""
        version = "s.id,s.state_version,s.archived_at"
        if "interaction" in ids:
            joins = "JOIN workbench_interactions i ON i.session_id=s.id"
            conditions += ["i.id=:interaction", owner_wait("i", True)]
            version += f""",i.id,i.status,i.target_state_version,i.expires_at,
                (i.expires_at IS NOT NULL AND i.expires_at<=statement_timestamp()),
                {ACTIONABLE}"""
        if "task" in ids:
            joins = "JOIN workbench_tasks t ON t.session_id=s.id"
            conditions += [
                "t.id=:task",
                "t.owner_actor_id=:owner",
                "t.project_id IS NOT DISTINCT FROM s.project_id",
                f"NOT {hidden_task('t')}",
            ]
            if "formalMatch" in selectors:
                conditions += [
                    "s.kind='expert'",
                    "t.profile_id=:profile AND t.profile_version=:profile_version",
                ]
                if "source" in ids:
                    conditions.append(
                        "t.original_input->'input'->>'source_session'=cast(cast(:source as uuid) as text)"
                    )
            if "commission" in selectors:
                conditions.extend(["s.kind='expert'", "s.archived_at IS NULL"])
            if "resource" in ids:
                conditions.append("""EXISTS (SELECT FROM workbench_resource_returns r
                    WHERE r.reference=:resource AND r.actor_id=:owner
                    AND r.project_id=s.project_id AND r.session_id=s.id
                    AND r.commission_id=:commission AND r.task_id=t.id AND r.expires_at>statement_timestamp())""")
            if "report" in ids:
                conditions.append("""EXISTS (SELECT FROM runtime_issue i
                    WHERE i.id=:report AND i.owner_id=:owner AND i.task_id=t.id
                    AND i.task_revision=t.state_version)""")
            version += ",t.id,t.state_version,t.state"
        query = f"""SELECT concat_ws('/',{version}), s.title
            FROM workbench_sessions s {joins} WHERE {" AND ".join(conditions)}"""
    async with (
        nullcontext(session)
        if session is not None
        else get_postgres().session_factory()
    ) as db:
        row = (
            await db.execute(
                text(query),
                dict(
                    ids,
                    owner=p.actor_id,
                    profile=FIND_EXPERT.profile_id,
                    profile_version=FIND_EXPERT.version,
                ),
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError()
        version, name = row
        kinds: dict[str, Kind] = {
            "interaction": "interaction",
            "task": "task",
            "thread": "conversation",
            "source": "conversation",
            "connection": "connection",
            "project": "project",
        }
        for field, kind in kinds.items():
            if field in ids:
                return selected(version, kind, ids[field], name)
        raise NotFoundError()
