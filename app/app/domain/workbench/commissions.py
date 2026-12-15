"""Read the business lineage from host receipts. Never group by question or cost."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from app.domain.workbench.ordinary_expert import ORDINARY_SOURCE

Task = dict[str, Any]


def _input(task: Task) -> dict[str, Any]:
    value = (task.get("original_input") or {}).get("input")
    return value if isinstance(value, dict) else {}


def _match(task: Task) -> bool:
    return task["profile_id"] == "FIND_EXPERT" and str(task["profile_version"]) == "5"


def task_role(task: Task) -> str:
    if _match(task):
        return "revision" if _input(task).get("revises") else "match"
    if task["profile_id"] == "FIND_EXPERT":
        return "planning" if str(task["profile_version"]) == "7" else "unknown"
    if task["pack_source"] == ORDINARY_SOURCE:
        return "execution"
    return "standalone"


def _valid(parent: Task, event: Task, child: Task) -> bool:
    if not _match(parent) or task_role(child) != event["role"]:
        return False
    if any(
        parent.get(key) != child.get(key)
        for key in ("owner_actor_id", "project_id", "tenant")
    ):
        return False
    pid = str(parent["id"])
    data = _input(child)
    if event["role"] == "revision":
        # Earlier revisions started a separate expert conversation.
        return data.get("revises") == pid
    if parent["session_id"] != child["session_id"]:
        return False
    if child.get("work_id") and child["work_id"] != pid:
        return False
    if event["role"] == "planning":
        return data.get("origin_task") == pid
    return (
        event["role"] == "execution"
        and data.get("match_task_id") == pid
        and (child.get("pack_snapshot") or {}).get("match_task_id") == pid
        and child.get("pack_digest") is not None
        and event["digest"] == child["pack_digest"]
    )


@dataclass(frozen=True)
class Commission:
    root: Task
    tasks: tuple[Task, ...]
    match: Task | None
    current: Task
    verified: bool

    @property
    def id(self) -> str:
        return str(self.root["id"])

    @property
    def last_activity(self):
        return max(t["activity_at"] for t in self.tasks)


def commissions(rows: list[Task]) -> list[Commission]:
    """Rebuild even pre-upgrade links at read time under the current owner's scope."""
    tasks = {str(t["id"]): t for t in rows}
    incoming: dict[str, list[str]] = defaultdict(list)
    edges: dict[str, list[str]] = defaultdict(list)
    uncertain: set[str] = set()
    for pid, parent in tasks.items():
        for receipt in parent.get("links") or ():
            cid = receipt["child"]
            child = tasks.get(cid)
            if not child or not _valid(parent, receipt, child):
                uncertain.add(pid)
                continue
            incoming[cid].append(pid)
            edges[pid].append(cid)
        for role in ("revision", "execution"):
            if sum(task_role(tasks[cid]) == role for cid in edges[pid]) > 1:
                uncertain.add(pid)
    visited: set[str] = set()
    result: list[Commission] = []
    for rid, root in tasks.items():
        role = task_role(root)
        if role not in ("match", "standalone"):
            continue
        match = root if role == "match" else None
        members = [root]
        visited.add(rid)
        current = root
        verified = root.get("work_id") in (None, rid)
        while match:
            mid = str(match["id"])
            if mid in uncertain or match.get("work_id") not in (None, mid):
                verified = False
                break
            children = edges[mid]
            if any(len(incoming[cid]) != 1 or cid in visited for cid in children):
                verified = False
                break
            plans = [
                tasks[cid] for cid in children if task_role(tasks[cid]) == "planning"
            ]
            next_steps = [
                tasks[cid] for cid in children if task_role(tasks[cid]) != "planning"
            ]
            if len(next_steps) > 1:
                verified = False
                break
            # Receipt order, not task timestamps, decides which replan is current.
            members.extend(plans)
            visited.update(children)
            if not next_steps:
                current = plans[-1] if plans and not match.get("ended") else match
                break
            current = next_steps[0]
            members.append(current)
            if task_role(current) == "execution":
                break
            match = current
        result.append(
            Commission(
                root, tuple(members), match, current, verified and rid not in uncertain
            )
        )
    # An orphan or ambiguous cycle remains separately inspectable, never silently charged to another request.
    for tid, task in tasks.items():
        if tid not in visited:
            result.append(Commission(task, (task,), None, task, False))
    return sorted(result, key=lambda c: (c.last_activity, c.id), reverse=True)
