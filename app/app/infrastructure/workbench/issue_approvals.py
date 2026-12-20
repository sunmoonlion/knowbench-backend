"""Read only approval statuses bound to the attempt the reporter chose."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import text

from app.application.dto.runtime_issue import (
    ApprovalCheck,
    ApprovalDecision,
    ApprovalStatus,
)
from app.application.workbench.resource_history import current_authority
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.native_approval import approval_options, business_subject
from app.domain.workbench.states import TASK_TERMINAL
from app.infrastructure.workbench.repository import WorkbenchRepository

# The outer caller verifies ownership, browser visibility, and (for staff) the
# current assignment. No prompt or account is returned by the projection.
_SOURCE = text("""
    SELECT i.id,i.session_id,i.task_id,i.attempt_id,i.created_at,i.status,
           i.subject_digest,i.prompt,i.kind,i.responded_by,i.consumed_at,i.expires_at,
           i.response->>'decision' AS choice,i.response->>'remember_read' AS remember,
           i.response->>'timeout' AS timeout,i.target_state_version,
           t.state,t.paused_at,t.state_version,t.active_attempt_id,t.cancel_requested_at,
           c.id AS call_id,c.status AS call_status,c.read_revoked_at,
           l.dispatch_at,l.sent_at,l.outcome,l.outcome_at,
           g.activated_at,g.expired_at,g.revoked_at,
           statement_timestamp() AS checked_at
    FROM workbench_tasks t
    JOIN workbench_sessions s ON s.id=t.session_id AND s.owner_actor_id=t.owner_actor_id
    JOIN workbench_attempts a ON a.task_id=t.id AND a.session_id=t.session_id
    JOIN workbench_interactions i ON i.task_id=t.id AND i.attempt_id=a.id AND i.session_id=s.id
    LEFT JOIN workbench_calls c ON c.interaction_id=i.id AND c.owner_actor_id=t.owner_actor_id
      AND c.session_id=s.id AND c.task_id=t.id AND c.attempt_id=a.id
      AND c.kind='tool' AND c.origin='managed' AND c.digest=i.subject_digest
      AND c.id::text=i.prompt#>>'{subject,capability_call_id}'
    LEFT JOIN workbench_approval_log l ON l.interaction_id=i.id AND l.session_id=s.id
      AND l.task_id=t.id AND l.source='user' AND l.decision=i.response->>'decision'
      AND l.channel_id IS NOT NULL AND l.rpc_id IS NOT NULL
      AND l.request_id=i.prompt#>>'{subject,request_id}'
      AND l.summary->>'threadId'=i.prompt#>>'{subject,threadId}'
      AND l.summary->>'turnId'=i.prompt#>>'{subject,turnId}'
      AND l.summary->>'itemId'=i.prompt#>>'{subject,itemId}'
    LEFT JOIN workbench_native_grants g ON g.id=l.interaction_id AND g.task_id=t.id
      AND g.attempt_id=a.id AND g.session_id=s.id AND g.granted_by=t.owner_actor_id
    WHERE t.owner_actor_id=:owner AND t.id=:task AND a.id=:attempt
      AND i.audience='owner' AND i.kind='tool_approval'
      AND (:all_rows OR i.id=any(cast(:ids as uuid[])))
    ORDER BY i.created_at,i.id
""")

_EVENTS = text("""
    SELECT event_type,created_at,payload->>'status' AS status
    FROM workbench_session_events
    WHERE session_id=:session AND task_id=:task AND attempt_id=:attempt
      AND kind='tool' AND payload->>'call_id'=:call
      AND ((event_type='capability/action_dispatch' AND payload->>'subject_digest'=:digest)
           OR event_type='capability/action_completed')
    ORDER BY cursor
""")


def _binding(row):
    # Include identifiers in the private binding, never the shared summary.
    return sha256(
        json.dumps(
            [
                row[k]
                for k in (
                    "id",
                    "session_id",
                    "task_id",
                    "attempt_id",
                    "created_at",
                    "subject_digest",
                    "prompt",
                    "call_id",
                )
            ],
            default=str,
            sort_keys=True,
        ).encode()
    ).hexdigest()


def _decision(row, owner, business) -> tuple[ApprovalDecision, datetime | None]:
    if row["status"] in ("expired", "cancelled"):
        return row["status"], row["consumed_at"]
    if row["status"] == "pending":
        if row["expires_at"] and row["expires_at"] <= row["checked_at"]:
            return "expired", row["expires_at"]
        if (
            row["state_version"] != row["target_state_version"]
            or row["active_attempt_id"] != row["attempt_id"]
            or row["cancel_requested_at"]
            or row["state"] in TASK_TERMINAL
        ):
            return "unverified", None
        return "pending", None
    if row["status"] != "consumed" or not row["consumed_at"]:
        return "unverified", None
    if row["timeout"] == "true":
        return "expired", row["consumed_at"]
    if str(row["responded_by"]) != str(owner):
        return "unverified", None
    choice = row["choice"]
    selected = (
        "accept_read_scope"
        if business and choice == "accept" and row["remember"] == "true"
        else choice
    )
    if not any(
        opt["value" if business else "id"] == selected for opt in approval_options(row)
    ):
        return "unverified", None
    results: dict[str, ApprovalDecision] = {
        "accept": "approved",
        "decline": "declined",
        "cancel": "cancelled",
    }
    if choice not in results:
        return "unverified", None
    return results[choice], row["consumed_at"]


async def _business(db, repo, owner, row, item):
    status = row["call_status"]
    events = (
        (
            await db.execute(
                _EVENTS,
                dict(
                    session=row["session_id"],
                    task=row["task_id"],
                    attempt=row["attempt_id"],
                    call=str(row["call_id"]),
                    digest=row["subject_digest"],
                ),
            )
        )
        .mappings()
        .all()
    )
    starts = [
        e.created_at
        for e in events
        if e.event_type == "capability/action_dispatch" and e.status == "dispatching"
    ]
    receipts = [
        e.created_at
        for e in events
        if e.event_type == "capability/action_completed" and e.status == status
    ]
    if len(starts) == 1:
        item.started_at = starts[0]
    if status in ("declined", "not_dispatched", "cancelled", "expired"):
        item.result = "unsent"
    elif status in ("pending_dispatch", "awaiting_approval"):
        item.result = (
            "unsent"
            if item.decision in ("expired", "cancelled", "declined")
            else "waiting"
        )
    elif status == "dispatching":
        item.result = "in_flight"
    elif status == "unknown":
        item.result = "unknown"
    elif status in ("succeeded", "failed") and len(receipts) == 1:
        item.received_at = receipts[0]
        item.result = "completed" if status == "succeeded" else "failed"
    if row["read_revoked_at"]:
        item.access = "withdrawn"
        item.withdrawn_at = row["read_revoked_at"]
        return
    try:
        usage = await repo.usage_evidence(str(owner), str(row["call_id"]))
        if (
            usage["task_id"] != row["task_id"]
            or usage["attempt_id"] != row["attempt_id"]
            or usage["session_id"] != row["session_id"]
        ):
            return
        current = await current_authority(repo, str(owner), usage)
    except (WorkbenchError, ValueError, TypeError, KeyError):
        # Preserve the evidence even when the current authority cannot be verified.
        return
    # The shared approval timeline reports a changed basis. Account repair is private.
    if current == "reauth_required":
        item.access = "changed"
    elif current in ("recorded", "changed", "expired", "withdrawn", "ended"):
        item.access = current


def _native(row, item):
    if item.decision == "pending":
        item.result = "waiting"
        return
    if item.decision not in ("approved", "declined", "cancelled"):
        return
    item.started_at = row["dispatch_at"]
    item.sent_at = row["sent_at"]
    if row["outcome"] in ("completed", "failed", "declined") and row["outcome_at"]:
        item.result = row["outcome"]
        item.received_at = row["outcome_at"]
    elif item.started_at or item.sent_at:
        item.result = "unknown"
    if row["revoked_at"]:
        item.access = "withdrawn"
        item.withdrawn_at = row["revoked_at"]
    elif row["expired_at"]:
        item.access = "expired"
    elif row["activated_at"]:
        item.access = "recorded"


async def approval_statuses(db, owner, task, attempt, *, expected=None):
    ids = [] if expected is None else [UUID(s) for s in expected]
    rows = (
        (
            await db.execute(
                _SOURCE,
                dict(
                    owner=owner,
                    task=task,
                    attempt=attempt,
                    all_rows=expected is None,
                    ids=ids,
                ),
            )
        )
        .mappings()
        .all()
    )
    bindings = {str(row["id"]): _binding(row) for row in rows}
    if len(rows) != len(bindings) or expected is not None and bindings != expected:
        return [], {}
    result = []
    repo = WorkbenchRepository(db, browser_view=True)
    for row in rows:
        item = ApprovalStatus(
            kind="unverified",
            requested_at=row["created_at"],
            decision="unverified",
            decided_at=None,
            started_at=None,
            sent_at=None,
            result="unverified",
            received_at=None,
            access="unverified",
            withdrawn_at=None,
        )
        result.append(item)
        prompt = row["prompt"]
        if (
            not isinstance(prompt, dict)
            or not isinstance(prompt.get("subject"), dict)
            or not isinstance(prompt.get("options"), list)
            or not approval_options(row)
        ):
            continue
        business = business_subject(row["prompt"]["subject"])
        if business and not row["call_id"]:
            continue
        item.kind = "business" if business else "codex"
        item.decision, item.decided_at = _decision(row, owner, business)
        if business:
            await _business(db, repo, owner, row, item)
        else:
            _native(row, item)
        if item.access not in ("ended", "expired", "withdrawn", "changed"):
            if row["state"] in TASK_TERMINAL or row["cancel_requested_at"]:
                item.access = "ended"
            elif row["paused_at"]:
                item.access = "paused"
    return result, {"attempt": str(attempt), "requests": bindings} if result else {}


async def check_reported_approvals(db, issue):
    scope = issue.facts.get("approval_scope")
    summary = issue.facts.get("execution") or {}
    if (
        not issue.task_id
        or issue.closed_at
        or not scope
        or not summary.get("approvals")
    ):
        return None
    try:
        items, _ = await approval_statuses(
            db,
            issue.owner_id,
            issue.task_id,
            UUID(scope["attempt"]),
            expected=scope["requests"],
        )
    except (ValueError, KeyError, TypeError):
        return None
    if not items or len(items) != len(summary["approvals"]):
        return None
    return ApprovalCheck(checked_at=datetime.now(UTC), items=items)
