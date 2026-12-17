"""Owner-scoped commission list, stable identity and read-only detail."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.catalog import expert_name
from app.domain.workbench.commissions import Commission, Task, commissions, task_role
from app.domain.workbench.errors import NotFound
from app.domain.workbench.states import TASK_TERMINAL
from app.domain.workbench.step_view import TERMINAL_WORDS, amount, money


def question_of(task: Task) -> str:
    given = (task.get("original_input") or {}).get("input") or {}
    if isinstance(given, str):
        return given
    for key in ("text", "question", "q"):
        if isinstance(given.get(key), str) and given[key].strip():
            return given[key].strip()
    return ""


def phase_of(item: Commission) -> str:
    if not item.verified:
        return "unverified"
    task = item.current
    if item.match and item.match.get("ended"):
        return "closed"
    if task["profile_id"] == "FIND_EXPERT":
        if task["state"] in TASK_TERMINAL:
            return "review"
        return "matching" if task_role(task) in ("match", "revision") else "planning"
    if task["state"] in TASK_TERMINAL:
        return "delivered" if task["delivered_at"] else "ended"
    return "execution"


def summary(item: Commission) -> Task:
    task = item.current
    phase = phase_of(item)
    totals: dict[str, Decimal] = defaultdict(Decimal)
    pending = []
    settled = True
    for row in item.tasks:
        budget = row.get("budget") or {}
        if row.get("cost_pending"):
            settled = False
        if not row.get("cost_pending") or row["consumed"]:
            totals[budget.get("currency") or "CNY"] += row["consumed"]
        settled &= amount(budget.get("used")) == row["consumed"]
        pending.extend(row["pending_ids"])
    return {
        "id": item.id,
        "project_id": str(task["project_id"]),
        "session_id": str(task["session_id"]),
        "task_id": str(task["id"]),
        "match_id": str(item.match["id"]) if item.match else None,
        "question": question_of(item.match or item.root),
        "expert": expert_name(task),
        "phase": phase,
        "state": task["state"],
        "state_word": TERMINAL_WORDS.get(task["state"])
        if phase in ("ended", "delivered")
        else None,
        "pending_ids": pending,
        "delivered_at": task["delivered_at"],
        "partial_count": task["partial"],
        "costs": [
            {"currency": unit, "spent": money(value)}
            for unit, value in sorted(totals.items())
        ],
        "cost_verified": settled and item.verified,
        "created_at": item.root["created_at"],
        "last_active_at": item.last_activity,
        "ended_at": item.last_activity
        if phase in ("ended", "closed", "delivered")
        else None,
    }


async def _delivery(repo: WorkbenchStore, item: Commission) -> Task | None:
    """Only the selected, verified final result, never intermediate payloads."""
    task = item.current
    if not item.verified or not task["delivered_at"]:
        return None
    tid = str(task["id"])
    artifact = await repo.get_artifact(
        task_id=tid, name=task["delivery_name"], version=task["delivery_version"]
    )
    if (
        not artifact
        or str(artifact["id"]) != str(task["terminal_result_ref"])
        or artifact["digest"] != task["delivery_digest"]
    ):
        raise NotFound("delivery unavailable")
    value = artifact["content"]
    if artifact["name"] == "handback":
        # Resolve the frozen final output pins only. Do not expose handback internals.
        outputs = {}
        for name, pin in (value.get("final_outputs") or {}).items():
            saved = await repo.get_artifact(
                task_id=tid, name=pin["name"], version=pin["version"]
            )
            if (
                not saved
                or str(saved["id"]) != str(pin["id"])
                or saved["digest"] != pin["digest"]
            ):
                raise NotFound("delivery unavailable")
            outputs[name] = saved["content"]
        if not outputs:
            return None
        value = outputs
    return {"id": str(artifact["id"]), "version": artifact["version"], "content": value}


async def detail(repo: WorkbenchStore, item: Commission) -> Task:
    return {
        **summary(item),
        "delivery": await _delivery(repo, item),
        "history": [
            {
                "task_id": str(task["id"]),
                "session_id": str(task["session_id"]),
                "role": task_role(task),
                "state": task["state"],
                "question": question_of(task),
                "at": task["created_at"],
                "spent": None
                if task.get("cost_pending") and not task["consumed"]
                else money(task["consumed"]),
                "currency": (task.get("budget") or {}).get("currency") or "CNY",
            }
            for task in item.tasks
        ],
    }


async def visible(
    repo: WorkbenchStore, owner: str, project_id: str | None = None
) -> list[Commission]:
    return commissions(
        await repo.commission_tasks(owner_actor_id=owner, project_id=project_id)
    )


async def task_location(repo: WorkbenchStore, owner: str, task_id: str) -> Task:
    """Resolve the exact visible commission for uploads and resource returns."""
    task = await repo.get_task(task_id, owner_actor_id=owner)
    session_id = str(task["session_id"])
    session = await repo.get_session(
        session_id, owner_actor_id=owner, visible_only=True
    )
    if session["archived_at"] or task["project_id"] != session["project_id"]:
        raise NotFound("task location unavailable")
    project_id = None
    if session["project_id"] is not None:
        project_id = str(session["project_id"])
        project = await repo.get_project(project_id, owner_actor_id=owner)
        if project["archived_at"]:
            raise NotFound("task location unavailable")
    elif session["kind"] != "chat":
        raise NotFound("task location unavailable")
    commission_id = None
    if session["kind"] == "expert":
        matches = [
            c
            for c in await visible(repo, owner, project_id)
            if c.verified
            and any(
                str(t["id"]) == task_id and str(t["session_id"]) == session_id
                for t in c.tasks
            )
        ]
        if len(matches) != 1:
            raise NotFound("commission unavailable")
        commission_id = matches[0].id
    return {
        "actor_id": owner,
        "task_id": task_id,
        "kind": session["kind"],
        "project_id": project_id,
        "session_id": session_id,
        "commission_id": commission_id,
    }


async def for_session(
    repo: WorkbenchStore,
    owner: str,
    project_id: str,
    session_id: str,
    selected: str | None,
) -> tuple[list[Task], Task | None]:
    session = await repo.get_session(session_id, owner_actor_id=owner)
    project = await repo.get_project(project_id, owner_actor_id=owner)
    if (
        str(session["project_id"]) != project_id
        or session["kind"] != "expert"
        or project.get("archived_at")
        or session.get("archived_at")
    ):
        raise NotFound("expert session not found")
    items = [
        c
        for c in await visible(repo, owner, project_id)
        if any(str(t["session_id"]) == session_id for t in c.tasks)
    ]
    if selected is not None:
        chosen = next((c for c in items if c.id == selected), None)
        if chosen is None:
            raise NotFound("commission not found")
    else:
        # Already ordered by activity and id. Opening the menu never moves the wheel.
        chosen = min(
            items,
            key=lambda c: (
                not any(t["pending_ids"] for t in c.tasks),
                str(c.current["id"]) != str(session["active_task_id"]),
                c.current["delivered_at"] is None,
            ),
            default=None,
        )
    return [summary(c) for c in items], await detail(repo, chosen) if chosen else None
