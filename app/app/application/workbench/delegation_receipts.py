"""Record child execution and expose receipt facts separately from private evidence."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import digest
from app.domain.workbench.formal_execution import expanded_plan, host_snapshot
from app.domain.workbench.formal_method_generated import ReviewPhaseStep

ASSIGNED = "method/delegationAssigned"
RETURNED = "method/delegationReceipt"
LATE = "method/delegationLateReceipt"


async def assign(
    repo,
    task,
    child,
    attempt_id,
    step,
    reference,
    decl,
    arguments,
    bindings,
    *,
    role_call=None,
):
    refs = role_call or {}
    payload = {
        "task_id": str(task["id"]),
        "parent_call_id": child["parent_call_id"],
        "child_call_id": refs.get("logical_child_call_id", child["id"]),
        "execution_call_id": child["id"],
        "role": refs.get("logical_role") or child["detail"].get("path") or [step.id],
        "attempt_id": attempt_id,
        "reference": reference.model_dump(mode="json"),
        "plan_digest": task["pack_digest"],
        "input_digest": digest(arguments),
        "inputs": bindings,
        "goal": decl.capability_declaration.purpose,
        "exclusions": decl.capability_declaration.excludes,
        "permissions": [r.requirement_id for r in decl.access_requirements],
        "acceptance": [r.model_dump(mode="json") for r in decl.how_to_validate],
    }
    await repo.append_event_once(
        session_id=str(task["session_id"]),
        task_id=str(task["id"]),
        attempt_id=attempt_id,
        kind="task",
        event_type=ASSIGNED,
        payload=payload,
        same={"attempt_id": attempt_id, "child_call_id": payload["child_call_id"]},
    )


async def return_subtree(repo, task, call, state, artifacts=(), failure=None):
    key = {"child_call_id": call["id"], "attempt_id": None, "state": state}
    await repo.append_event_once(
        session_id=str(task["session_id"]),
        task_id=str(task["id"]),
        kind="task",
        event_type=RETURNED,
        same=key,
        payload={
            **key,
            "role": call["detail"]["path"],
            "plan_digest": task["pack_digest"],
            "input_digest": call["detail"]["arguments_digest"],
            "reference": call["detail"]["reference"],
            "artifacts": list(artifacts),
            "failure": failure,
            "executor": {},
            "cost": None,
            "cost_pending": False,
            "operation_call_id": None,
        },
    )


async def record_state(
    repo, task, attempt, target, artifacts, failure_code, consumed, pending
):
    refs = attempt["refs"]
    if (
        not refs.get("method_call_id")
        or refs.get("kind") != "formal_orchestration_step"
    ):
        return
    # State events carry the exact attempt and charged account. No request body or
    # private report is copied to the parent's handoff view.
    quote = refs.get("instruction_quote") or {}
    payload = {
        "child_call_id": refs.get("logical_child_call_id", refs["method_call_id"]),
        "execution_call_id": refs["method_call_id"],
        "attempt_id": str(attempt["id"]),
        "role": refs.get("logical_role") or refs.get("path") or [refs["slot"]],
        "state": str(target),
        "plan_digest": refs["snapshot_digest"],
        "input_digest": refs.get("arguments_digest"),
        "reference": refs.get("reference"),
        "artifacts": artifacts or [],
        "operation_call_id": refs.get("capability_call_id"),
        "failure": failure_code,
        "cost": None if pending else str(consumed),
        "cost_pending": pending,
        "executor": {
            k: v
            for k, v in {
                "provider": quote.get("provider"),
                "model": quote.get("model"),
                "reported_model": (refs.get("instruction_usage") or {}).get("model"),
                "gateway": (refs.get("instruction_gateway") or {}).get("uid"),
                **(refs.get("instruction_thread") or {}),
            }.items()
            if v is not None
        },
    }
    await repo.append_event(
        session_id=str(task["session_id"]),
        task_id=str(task["id"]),
        attempt_id=str(attempt["id"]),
        kind="task",
        event_type=RETURNED,
        payload=payload,
    )


async def record_late(repo, task, attempt, operation_id, status, result):
    refs = attempt.get("refs") or {}
    if (
        refs.get("kind") != "formal_orchestration_step"
        or refs.get("capability_call_id") != operation_id
    ):
        return
    identity = {
        "child_call_id": refs.get("logical_child_call_id", refs["method_call_id"]),
        "execution_call_id": refs["method_call_id"],
        "attempt_id": str(attempt["id"]),
        "operation_call_id": operation_id,
        "result_digest": digest(result),
        "status": status,
    }
    await repo.append_event_once(
        session_id=str(task["session_id"]),
        task_id=str(task["id"]),
        attempt_id=str(attempt["id"]),
        kind="task",
        event_type=LATE,
        same=identity,
        payload=identity,
    )


def _versions(receipt, stored):
    # Only a receipt's own immutable references are evidence. No lookup by
    # latest name, no preview of output values, even after a successful run.
    result = []
    if receipt["state"] != "COMPLETED":
        return result
    for ref in receipt["artifacts"]:
        item = stored.get(str(ref.get("id")))
        if (
            item
            and all(item[k] == ref.get(k) for k in ("name", "version", "digest"))
            and str(item["attempt_id"] or "") == str(receipt["attempt_id"] or "")
        ):
            result.append(
                {
                    "id": str(item["id"]),
                    "version": item["version"],
                    "digest": item["digest"],
                }
            )
    return result


type Row = dict[str, Any]
type Charges = Mapping[str, tuple[str | None, bool]]


def _charges(entries: Sequence[Row], attempts: Sequence[Row]) -> Charges:
    """Project the current charge per attempt without rewriting its business receipt."""
    costs: defaultdict[str, Decimal] = defaultdict(Decimal)
    open_scripts = set()
    metered = set()
    for entry in entries:
        aid = str(entry["attempt_id"])
        if entry["entry"] == "consume":
            costs[aid] += entry["amount"]
        if entry["script_call_id"]:
            key = (aid, str(entry["script_call_id"]))
            if entry["entry"] == "reserve":
                open_scripts.add(key)
            elif entry["entry"] == "consume":
                metered.add(key)
    pending = {aid for aid, _ in open_scripts - metered}
    pending.update(
        str(attempt["id"])
        for attempt in attempts
        if (attempt.get("refs") or {}).get("usage_pending")
    )
    return {aid: (str(value), False) for aid, value in costs.items()} | {
        aid: (None, True) for aid in pending
    }


def _round(
    request: Row,
    receipts: Sequence[Row],
    late: Sequence[Row],
    stored: dict[str, Row],
    charges: Charges,
) -> Row:
    execution = request["execution_call_id"]
    visible = []
    for row in receipts:
        if (
            row.get("execution_call_id", row["child_call_id"]) != execution
            or row["plan_digest"] != request["plan_digest"]
            or row["role"] != request["role"]
        ):
            continue
        amount, pending = charges.get(
            row["attempt_id"], (row["cost"], row["cost_pending"])
        )
        visible.append(
            {
                "attempt_id": row["attempt_id"],
                "state": row["state"],
                "artifacts": _versions(row, stored),
                "cost": amount,
                "cost_pending": pending,
                "executor": {
                    k: v
                    for k, v in row["executor"].items()
                    if k in ("model", "reported_model")
                },
            }
        )
    return {
        "request": {
            "role": request["role"],
            "attempt_id": request["attempt_id"],
            "version": request["reference"]["version"],
        },
        "receipts": visible,
        "late": [
            {"status": row["status"], "operation_call_id": row["operation_call_id"]}
            for row in late
            if row["execution_call_id"] == execution
        ],
    }


async def handoffs(
    repo: WorkbenchStore, owner: str, task_id: str
) -> dict[str, list[Row]]:
    async with repo.transaction():
        task = await repo.get_task(task_id, owner_actor_id=owner)
        events = await repo.list_task_events(task_id, types=(ASSIGNED, RETURNED, LATE))
        parents, receipts, late = {}, {}, {}
        for event in events:
            row = event["payload"]
            child = row["child_call_id"]
            key = (child, row["attempt_id"])
            if event["type"] == ASSIGNED:
                if (
                    row["task_id"] == task_id
                    and row["plan_digest"] == task["pack_digest"]
                ):
                    children = parents.setdefault(row["parent_call_id"], {})
                    children.setdefault(child, []).append(row)
            elif event["type"] == RETURNED:
                receipts.setdefault(key, []).append(row)
            else:
                late.setdefault(key, []).append(row)
        if not parents:
            return {"parents": []}
        charges = _charges(
            await repo.ledger_list(task_id), await repo.list_attempts(task_id)
        )
        stored = {str(a["id"]): a for a in await repo.list_artifacts(task_id)}
        result = []
        plan = expanded_plan(host_snapshot(task))
        by_id = {c["id"]: c for c in await repo.list_task_calls(owner, task_id)}
        for parent, children in parents.items():
            if parent not in by_id:
                continue
            items = []
            for child, rounds in children.items():
                history = []
                for request in rounds:
                    execution = by_id.get(request["execution_call_id"])
                    if not execution or execution["parent_call_id"] != parent:
                        continue
                    key = (child, request["attempt_id"])
                    history.append(
                        _round(
                            request,
                            receipts.get(key, ()),
                            late.get(key, ()),
                            stored,
                            charges,
                        )
                    )
                if not history:
                    continue
                final = history[-1]["receipts"]
                items.append(
                    {
                        "child_call_id": child,
                        "rounds": history,
                        "state": final[-1]["state"] if final else "CREATED",
                    }
                )
            if not items:
                continue
            parent_path = tuple(by_id[parent]["detail"].get("path", []))
            expected = (
                [
                    [n.step.role]
                    if isinstance(n.step, ReviewPhaseStep)
                    else list(n.path)
                    for n in plan.nodes
                    if n.parent_path == parent_path
                ]
                if plan
                else []
            )
            actual = [item["rounds"][0]["request"]["role"] for item in items]
            missing = [
                list(role)
                for role in dict.fromkeys(map(tuple, expected))
                if list(role) not in actual
            ]
            result.append(
                {"parent_call_id": parent, "children": items, "missing": missing}
            )
        return {"parents": result}
