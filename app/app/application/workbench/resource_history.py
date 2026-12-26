"""Read the original ledger only. Opening a page never runs a connector or recovery."""

from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.native_mcp import permission_id
from app.application.workbench.script_usage import confirmed_charges, meter_matches
from app.domain.workbench.billing_receipt import verified_receipt
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion, WorkbenchError
from app.domain.workbench.program_drafts import DraftSource
from app.domain.workbench.resource_history import (
    UsageDetail,
    UsageFilters,
    UsageItem,
    UsagePage,
)

if TYPE_CHECKING:
    from app.application.workbench.formal_methods import FormalMethods


async def _script_billing(
    repo: WorkbenchStore, owner: str, row: dict[str, Any], meters: list[dict[str, Any]]
) -> tuple[dict[UUID, Decimal], Literal["CNY", "USD"] | None]:
    if not row["script_debit"]:
        return {}, None
    ref = row["record_id"]
    proofs = await repo.script_meters(owner, [ref])
    if len(proofs) != 1 or proofs[0]["id"] != ref:
        return {}, None
    proof = proofs[0]
    if meter_matches(proof):
        return {ref: proof["amount"]}, None
    # An acknowledged invoice and permission to look up a missing one are
    # distinct. Match the authorized usage view to the debit and container.
    if (
        row["resource"] == "program"
        and row["status"] in ("succeeded", "failed", "unknown", "cancelled")
        and row["attempt_id"]
        and row["task_id"]
        and row["cost_receipts"]
        and any(
            m["ref"] == ref
            and m["fact"] == proof["fact"]
            and m["ack"] == proof["ack"]
            and m["issue"] == proof["issue"]
            for m in meters
        )
        and meter_matches(proof, purpose="lookup")
    ):
        return {}, proof["fact"]["currency"]
    return {}, None


def _item(row: dict[str, Any], charges: dict[UUID, Decimal]) -> dict[str, Any]:
    amount = charges.get(row["record_id"])
    fee = (
        "confirmed"
        if amount is not None
        else "task"
        if row["cost_receipts"] and not row["script_debit"]
        else "unconfirmed"
    )
    item = {k: row.get(k) for k in UsageItem.model_fields}
    item.update(
        amount=str(amount) if amount is not None else None,
        currency=row["task_currency"] if amount is not None else None,
        fee=fee,
        group_size=row.get("group_size", 1),
    )
    return item


def _seek(
    owner: str, filters: UsageFilters, now: datetime
) -> tuple[datetime, tuple[datetime, UUID] | None]:
    if not filters.cursor:
        return min(filters.as_of or now, now), None
    try:
        stamp, at, after, check = (
            urlsafe_b64decode(filters.cursor).decode("ascii").split("|")
        )
        end, before = datetime.fromisoformat(stamp), datetime.fromisoformat(at)
        if (
            not end.tzinfo
            or not before.tzinfo
            or before > end
            or end > now
            or check != _binding(owner, filters, stamp, at, after)
        ):
            raise ValueError
        return end, (before, UUID(after))
    except (ValueError, UnicodeError) as exc:
        raise StaleStateVersion(
            "Reload history after changing accounts or filters"
        ) from exc


def _binding(owner: str, filters: UsageFilters, stamp: str, at: str, after: str) -> str:
    return digest(
        [
            str(owner),
            filters.model_dump(mode="json", exclude={"cursor"}),
            stamp,
            at,
            after,
        ]
    )


async def history(repo: WorkbenchStore, owner: str, filters: UsageFilters) -> UsagePage:
    end, after = _seek(owner, filters, await repo.history_clock())
    rows = await repo.usage_rows(owner, filters, end, after)
    counts = rows[0]
    cursor = None
    if len(rows) > filters.limit:
        rows = rows[: filters.limit]
        stamp, at, last = (
            end.isoformat(),
            rows[-1]["at"].isoformat(),
            str(rows[-1]["group_id"]),
        )
        check = _binding(owner, filters, stamp, at, last)
        cursor = urlsafe_b64encode(
            "|".join((stamp, at, last, check)).encode("ascii")
        ).decode("ascii")
    charges = await confirmed_charges(
        repo, owner, [r["record_id"] for r in rows if r["script_debit"]]
    )
    return UsagePage(
        items=[UsageItem(**_item(r, charges)) for r in rows if r["record_id"]],
        cursor=cursor,
        as_of=end,
        total=counts["total"],
        groups=counts["groups"],
        matched=counts["matched"],
        visible=counts["visible"],
    )


def _current(row: dict[str, Any]) -> str:
    d = row["d"]
    # A revoked grant remains revoked even when its account also needs repair.
    if row["read_key"]:
        if not row["read_id"]:
            return "unknown"
        if row["revoked"]:
            return "withdrawn"
        if row["valid_until"] <= row["checked_at"]:
            return "expired"
    decision = (d.get("method") or {}).get("decision_id")
    if decision:
        if not row["decision_revision"] or not row["path_expiry"]:
            return "unknown"
        if decision != str(row["latest_id"]):
            return "withdrawn" if row["latest_action"] == "withdraw" else "changed"
        if datetime.fromisoformat(row["path_expiry"]) <= row["checked_at"]:
            return "expired"
    if row["authority_key"]:
        grant = row["auth_now"]
        if not grant:
            return "unknown"
        if grant["revoked"]:
            return "withdrawn"
        if datetime.fromisoformat(grant["expires_at"]) <= row["checked_at"]:
            return "expired"
        if row["auth_rev"] != d["authorization"].get("revision"):
            return "changed"
    if row["asset_state"] == "reauth_required":
        return "reauth_required"
    if row["asset_state"] and row["asset_state"] != "active" or row["withdrawn_at"]:
        return "withdrawn"
    if row["disabled_at"] or (
        row["control_changed_at"] and row["control_changed_at"] > row["at"]
    ):
        return "changed"
    if row["asset_revision"] is not None and d.get("revision") != row["asset_revision"]:
        return "changed"
    if row["task_state"] in ("CANCELLED", "REJECTED", "FAILED", "SUCCEEDED"):
        return "ended"
    if row["origin"] == "skill":
        if row["installed_digest"] != d.get("digest"):
            return "changed"
        if d.get("scope_id") != row["current_scope"] or row["scope_state"] not in (
            "prepared",
            "applied",
        ):
            return "ended"
    if d.get("selection_revision") and d["selection_revision"] != row["selection_now"]:
        return "changed"
    if row["auth_id"] or row["source_id"] or row["asset_state"]:
        return "recorded"
    return "unknown"


def _decision(row: dict[str, Any]) -> str:
    d = row["d"]
    if d.get("business_approval_ref"):
        return "early"
    if row["read_key"] and not row["interaction_id"]:
        return "reused"
    if row["interaction_id"]:
        if row["raw_status"] == "declined":
            return "declined"
        if row["question"] == "cancelled":
            return "cancelled"
        if (
            row["raw_status"] == "expired"
            or row["question"] == "expired"
            or (
                row["question"] == "pending"
                and row["question_until"]
                and row["question_until"] <= row["checked_at"]
            )
        ):
            return "expired"
        return {"pending": "pending", "consumed": "answered"}.get(
            row["question"], "unknown"
        )
    if d.get("approval_digest"):
        return "submission"
    return "none"


async def current_authority(
    repo: WorkbenchStore, owner: str, row: dict[str, Any]
) -> str:
    """Read a single operation's current local evidence without preparing work."""
    from app.domain.workbench.method_authorization import (
        MethodAuthorization,
        check_delegation,
    )

    current = _current(row)
    if current == "recorded" and row["auth_now"]:
        try:
            active = MethodAuthorization.model_validate(row["auth_now"])
            seen = set()
            while active.parent_call_id:
                if active.parent_call_id in seen:
                    raise ValueError
                seen.add(active.parent_call_id)
                parent = MethodAuthorization.model_validate(
                    await repo.method_authorization(owner, str(active.parent_call_id))
                )
                check_delegation(parent, active, now=row["checked_at"])
                active = parent
        except (ValueError, WorkbenchError):
            current = "changed"
    return current


async def detail(
    repo: WorkbenchStore,
    owner: str,
    record_id: UUID,
    *,
    methods: FormalMethods | None = None,
) -> UsageDetail:
    from app.domain.workbench.formal_method_generated import MethodRef

    row = await repo.usage_evidence(owner, record_id)
    d = row["d"]
    draft = None
    if row.get("trial_id") and "draft_id" in (row["src"] or {}):
        draft = DraftSource.model_validate(row["src"]).pin()
    operation = d.get("operation") or {}
    authorization = d.get("authorization") or {}
    current = await current_authority(repo, owner, row)
    if row.get("platform_basis"):
        from app.application.workbench.platform_programs import trial_authority

        current = await trial_authority(methods, owner, row, current)
    args = d.get("arguments")
    result = d.get("result")
    authority = (
        "platform"
        if row.get("platform_basis")
        else "read"
        if row["read_key"]
        else "method"
        if row["authority_key"] or (d.get("method") or {}).get("decision_id")
        else "selection"
        if d.get("selection_revision")
        else "version"
        if row["source_id"]
        else "platform"
        if row["origin"] == "platform"
        else "unknown"
    )
    duration = None
    if row["status"] in ("succeeded", "failed", "cancelled", "blocked"):
        duration = max(0, round((row["receipt_at"] - row["at"]).total_seconds() * 1000))
    delivery = {
        "not_dispatched": "stopped",
        "declined": "stopped",
        "expired": "stopped",
        "pending_dispatch": "queued",
        "awaiting_approval": "waiting",
    }.get(row["raw_status"])
    if row["status"] == "blocked":
        delivery = "stopped"
    reason = (
        row["raw_status"]
        if row["raw_status"] in ("declined", "expired", "not_dispatched")
        else None
    )
    ref = (
        MethodRef.model_validate(row["reference"]).model_dump(mode="json")
        if row["reference"]
        else None
    )
    if draft:
        evidence = draft.digest
    elif row["source_id"]:
        evidence = row["src"].get("digest")
    elif row["origin"] == "skill":
        evidence = d.get("digest")
    else:
        evidence = (
            row["registration_digest"]
            if row["installed_id"] or row["origin"] == "platform"
            else None
        )
    from app.domain.workbench.call_approval import approval_preview, recorded_zero_cost
    from app.domain.workbench.capability_contract import ConnectorApproval

    preview = None
    if (
        row["origin"] == "managed"
        and row["installed_id"]
        and row["asset_state"] == "active"
        and row["asset_revision"] == d.get("revision")
    ):
        raw = approval_preview(
            {
                "detail": d,
                "digest": row["action_digest"],
                "read_scope_key": row["read_scope_until"],
                "origin_read_revoked_at": row["revoked"],
            }
        )
        if raw:
            preview = ConnectorApproval.model_validate(raw)
    provider_fee = None
    if row["origin"] == "managed" and row["resource"] == "mcp":
        # Losing access removes private terms, not the original fee basis.
        zero = (
            preview.verified_zero_cost
            if preview
            else recorded_zero_cost(d, row["action_digest"])
        )
        provider_fee = "no_increment" if zero else "unverified"
    permission = permission_id(row)
    meters = await repo.resource_meters(owner, row)
    charges, pending_currency = await _script_billing(repo, owner, row, meters)
    receipts = [
        receipt
        for meter in meters
        if not meter["issue"]
        and (receipt := verified_receipt(meter))
        and (receipt.kind != "script" or receipt.reference in charges)
    ]
    return UsageDetail(
        **_item(row, charges),
        trial_id=row.get("trial_id"),
        draft=draft,
        skill_read_id=row["skill_read_id"],
        approval=preview,
        read_withdrawn=bool(row["revoked"]),
        project_id=row["project_id"],
        environment_id=row["environment_id"],
        control=row["task_state"],
        model=row["model"] if row["turn_id"] else None,
        role=row["role"],
        turn_id=row["turn_id"],
        duration_ms=duration,
        purpose=row["purpose"],
        effect=operation.get("effect"),
        evidence=evidence,
        reference=ref,
        approval_id=row["read_id"],
        decision_id=(d.get("method") or {}).get("decision_id"),
        authorization_id=row["auth_id"],
        authorization_revision=row["decision_revision"]
        or authorization.get("revision", d.get("selection_revision")),
        authority="draft" if draft else authority,
        decision=_decision(row),
        current="recorded" if draft else current,
        native="not_applicable"
        if row["mode"] == "direct"
        else "allowed_once"
        if permission
        else "unknown",
        native_permission_id=permission,
        cost_receipts=row["cost_receipts"] or [],
        billing_receipts=receipts,
        pending_script_currency=pending_currency,
        provider_fee=provider_fee,
        billing_pending=not receipts
        or len(receipts) != len(meters)
        or any(m["ack"]["nature"] == "unverified" for m in meters),
        input_count=len(args) if isinstance(args, dict) else None,
        output_count=len(result) if isinstance(result, (dict, list)) else None,
        delivery=delivery,
        cancel_pending=bool(
            row["cancel_requested_at"]
            and row["status"] in ("running", "pending", "unknown")
        ),
        reason=reason,
    )
