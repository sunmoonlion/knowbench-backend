"""Locate the original project, thread or commission. Never trigger work."""

from uuid import UUID

from sqlalchemy import text

from app.application.errors.exceptions import NotFoundError
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.workbench.repository import _test_session, _test_task

ID = r"[0-9a-fA-F-]{36}"
PAGES = (
    rf"workbench(?:/(?:projects(?:/{ID}(?:/c/{ID}|/expert/new)?)?|chat/{ID}"
    r"|settings(?:/[a-z-]+)?|methods|memory|machines|expert))?"
)
SELECTORS = {"mode", "project", "ref", "task", "conversation"}


async def revision(p: Principal, page: str, selectors: dict[str, str]) -> str:
    parts = page.split("/")
    try:
        project = (
            parts[2]
            if len(parts) > 2 and parts[1] == "projects"
            else selectors.get("project")
        )
        conversation = (
            parts[-1]
            if len(parts) > 2 and parts[-2] in ("chat", "c")
            else selectors.get("conversation")
        )
        task = selectors.get("task") or selectors.get("ref")
        ids = {
            k: UUID(v)
            for k, v in {
                "project": project,
                "thread": conversation,
                "task": task,
            }.items()
            if v
        }
    except ValueError:
        raise NotFoundError() from None
    if not ids:
        return "home"
    async with get_postgres().session_factory() as db:
        if "task" in ids or "thread" in ids:
            where = ["s.owner_actor_id=:owner", f"NOT {_test_session('s')}"]
            if "project" in ids:
                where.append("s.project_id=:project")
            if "thread" in ids:
                where.append("s.id=:thread")
            if "task" in ids:
                where += [
                    "t.id=:task",
                    "t.owner_actor_id=:owner",
                    f"NOT {_test_task('t')}",
                ]
            query = f"""
                SELECT concat_ws('/', s.state_version, s.archived_at, t.state_version,t.state)
                FROM workbench_sessions s LEFT JOIN workbench_tasks t ON t.session_id=s.id
                WHERE {" AND ".join(where)} ORDER BY t.updated_at DESC NULLS LAST LIMIT 1
            """
        else:
            query = "SELECT updated_at FROM workbench_projects WHERE id=:project AND owner_actor_id=:owner"
        value = await db.scalar(text(query), dict(ids, owner=p.actor_id))
        if value is None:
            raise NotFoundError()
        return str(value)
