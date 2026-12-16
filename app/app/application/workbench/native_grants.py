"""Owner-only native execution permissions. Repeating a revoke can only affect its original IDs."""

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.errors import NotFound, StaleStateVersion
from app.domain.workbench.states import TASK_TERMINAL


async def native_permissions(
    repo: WorkbenchStore, task_id: str, owner: str, *, revoke: list[str] | None = None
) -> dict:
    async with repo.transaction():
        task = await repo.get_task(
            task_id, owner_actor_id=owner, for_update=revoke is not None
        )
        session = await repo.get_session(
            str(task["session_id"]), owner_actor_id=owner, visible_only=True
        )
        rows = await repo.native_grants(task_id, owner)
        if revoke is not None:
            by_id = {str(r["id"]): r for r in rows}
            if any(i not in by_id for i in revoke):
                raise NotFound("Permission not found in this task")
            if (
                task["state"] in TASK_TERMINAL
                or task["cancel_requested_at"]
                or str(session["active_task_id"]) != task_id
                or any(by_id[i]["expired_at"] for i in revoke)
            ):
                raise StaleStateVersion(
                    "This execution ended. Reload its permission history."
                )
            changed = await repo.revoke_native_grants(task_id, owner, revoke)
            if changed:
                await repo.append_event(
                    session_id=str(session["id"]),
                    task_id=task_id,
                    kind="approval",
                    event_type="approval/revoked",
                    payload={"grant_ids": sorted(changed)},
                )
            rows = await repo.native_grants(task_id, owner)
        active = []
        history = []
        for record in rows:
            current = (
                not record["expired_at"]
                and not record["revoked_at"]
                and record["activated_at"]
                and str(session.get("active_task_id")) == task_id
                and str(task.get("active_attempt_id")) == record["scope"]["attempt_id"]
                and not task.get("cancel_requested_at")
                and task["state"] not in TASK_TERMINAL
            )
            visible = {
                **record,
                "id": str(record["id"]),
                "scope": {
                    k: v
                    for k, v in record["scope"].items()
                    if k not in ("digest", "binding")
                },
            }
            (active if current else history).append(visible)
        return {
            "task_id": task_id,
            "count": len(active),
            "active": active,
            "history": history,
        }
