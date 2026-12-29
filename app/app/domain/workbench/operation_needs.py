"""A request for one missing operation in a conversation. It confers no authority."""

import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.workbench.capabilities import SESSION_TOOL_LIMIT, Strict
from app.domain.workbench.capability_contract import BrowserScope, LocalScope
from app.domain.workbench.operation_defaults import operation_pin, reviewed_operation
from app.domain.workbench.turn_budget import TurnBudget

HELPER = "request_session_operation"
Text = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class MissingOperation(Strict):
    operation: Text
    reference: Digest | None = None
    reason: str = Field(min_length=1, max_length=360, pattern=r"\S")
    service: Text | None = None
    account: Text | None = None


class OperationOption(Strict):
    browser: BrowserScope | None = None
    local: LocalScope | None = None
    key: str
    connection_id: UUID
    revision: int
    name: str
    account: str
    service: str
    operation: str
    description: str
    effect: Literal["read", "write", "send"]
    proof: Digest
    selected: bool


class OperationStop(Strict):
    decision_id: UUID


class OperationDecision(Strict):
    decision_id: UUID
    action: Literal["enable", "enable_once", "decline"]
    revision: int = Field(ge=0, strict=True)
    proof: Digest | None = None
    platform_budget: TurnBudget | None = None

    @model_validator(mode="after")
    def confirm(self):
        if self.action != "decline" and not (self.proof and self.platform_budget):
            raise ValueError("Confirm one operation and the next turn's spending limit")
        if self.action == "decline" and (self.proof or self.platform_budget):
            raise ValueError("Declining does not accept an operation or budget")
        return self


Reason = Literal[
    "stopped",
    "replaced",
    "control",
    "account",
    "operation",
    "capacity",
    "runtime",
    "original_action",
    "model",
    "sandbox",
    "not_loaded",
    "dispatch",
    "another",
    "unconfirmed",
    "selection",
    "project",
]


class OperationNeed(Strict):
    id: UUID
    request_id: str
    turn_id: str
    raised_at: datetime
    demand: MissingOperation
    temporary: bool
    status: Literal[
        "open",
        "declined",
        "waiting",
        "queued",
        "started",
        "completed",
        "cancelled",
        "blocked",
        "checking",
        "replaced",
    ]
    reason: Reason | None
    revision: int
    options: list[OperationOption]
    choice: OperationOption | None
    decision_id: UUID | None
    platform_budget: TurnBudget | None
    continuation_id: str | None
    continuation_turn: str | None
    call_ids: list[UUID]


class OperationNeeds(Strict):
    session_id: UUID
    items: list[OperationNeed]


def normalized(value):
    return " ".join(value.casefold().split())


def account_names(asset):
    detail = asset["detail"]
    return {
        normalized(value)
        for value in (
            asset["name"],
            detail.get("account_label"),
            (detail.get("oauth") or {}).get("account_id"),
        )
        if value and value.strip()
    }


def connections(assets):
    from app.domain.workbench.capabilities import external_account

    return [
        asset
        for asset in assets
        if asset["kind"] == "connection" and not external_account(asset)
    ]


def _mentions(source, label):
    # English words and account IDs must end at an identifier boundary.
    # Chinese labels may directly follow an instruction or precede a verb.
    word = r"[a-z0-9_@]"
    left = rf"(?<!{word})(?<!{word}[.+-])" if re.match(word, label) else ""
    right = rf"(?!{word}|[.+-]{word})" if re.match(word, label[-1]) else ""
    return re.finditer(left + re.escape(label) + right, source)


def named_targets(assets, demand, question):
    """A label can narrow a search. The user still confirms a specific immutable ID."""
    literal = normalized(demand.account or "")
    source = normalized(question)
    names = {a["id"]: account_names(a) for a in connections(assets)}
    spans = {
        (m.start(), m.end(), uid)
        for uid, labels in names.items()
        for label in labels
        if len(label) > 1
        for m in _mentions(source, label)
    }
    # A longer matching label masks a name embedded inside it, even if revoked.
    stated = set()
    last = (-1, -1)
    for start, end, uid in sorted(spans, key=lambda span: (span[0], -span[1])):
        if end > last[1] or (start, end) == last:
            stated.add(uid)
            last = (start, end)
    if literal:
        matches = {uid for uid, labels in names.items() if literal in labels}
        if stated:
            return sorted(matches & stated)
        if not any(_mentions(source, literal)):
            return []
        return sorted(matches) if matches else None
    return sorted(stated) if stated else None


def choices(catalog, assets, directory, demand, targets, detail):
    from app.domain.workbench.capabilities import CapabilityError, digest, tool_key
    from app.domain.workbench.mcp_refresh import selection_current
    from app.domain.workbench.mcp_services import current_service

    selector = normalized(demand.operation)
    requested = normalized(demand.service or "")
    named = normalized(demand.account or "")
    available = []
    seen = False
    for asset in connections(assets):
        uid = asset["id"]
        info = asset["detail"]
        if targets is not None and uid not in targets:
            continue
        if named and named not in account_names(asset):
            continue
        service = current_service(directory, info)
        if not service or asset["status"] != "active":
            continue
        if requested and requested not in {
            normalized(service.name),
            normalized(service.provider),
            normalized(str(service.service_id)),
        }:
            continue
        seen = True
        for tool in info.get("tools", []):
            try:
                policy = reviewed_operation(catalog, asset, tool)
            except CapabilityError:
                continue
            if selector not in {
                normalized(tool["name"]),
                normalized(policy.operation),
                normalized(policy.capability_ref),
            } and (
                len(selector) < 2
                or selector not in normalized(tool.get("description") or "")
            ):
                continue
            key = tool_key(uid, tool["name"])
            proof = digest(
                [
                    key,
                    asset["revision"],
                    service.fingerprint,
                    policy.policy_digest,
                    policy.descriptor_digest,
                ]
            )
            selected = (
                key in detail.get("tools", [])
                and detail.get("operation_pins", {}).get(key)
                == operation_pin(asset, policy)
                and selection_current(
                    asset,
                    tool["name"],
                    detail.get("bindings", {}).get(uid),
                    personal=True,
                )
            )
            available.append(
                OperationOption(
                    key=key,
                    connection_id=uid,
                    revision=asset["revision"],
                    name=asset["name"],
                    account=info["account_label"],
                    service=service.name,
                    operation=tool["name"],
                    description=(tool.get("description") or "")[:500],
                    effect=policy.effect,
                    **policy.lookup_terms(),
                    proof=proof,
                    selected=selected,
                )
            )
    return available, None if available else "operation" if seen else "account"


def append_operation(detail, choice, asset, catalog):
    """Preserve manual selections and Skill mode, including any unrelated unresolved items."""
    from app.domain.workbench.capabilities import connection_prefix, tool_key
    from app.domain.workbench.errors import StaleStateVersion
    from app.domain.workbench.mcp_refresh import selection_current

    tools = list(detail.get("tools", []))
    bindings = dict(detail.get("bindings", {}))
    uid = asset["id"]
    old = bindings.get(uid)
    if old != asset["revision"]:
        # Bindings are per account. Re-pinning must not enable other stale operations.
        names = {tool_key(uid, t["name"]): t["name"] for t in asset["detail"]["tools"]}
        for key in tools:
            if key != choice.key and key.startswith(connection_prefix(uid)):
                if key not in names or not selection_current(
                    asset, names[key], old, personal=True
                ):
                    raise StaleStateVersion(
                        "Check other changed operations on this account first"
                    )
    if choice.key not in tools:
        if len(tools) >= SESSION_TOOL_LIMIT:
            raise StaleStateVersion("Review the selection before adding an operation")
        tools.append(choice.key)
    bindings[uid] = choice.revision
    tool = next(t for t in asset["detail"]["tools"] if t["name"] == choice.operation)
    pin = operation_pin(asset, reviewed_operation(catalog, asset, tool))
    return {
        **detail,
        "tools": tools,
        "bindings": bindings,
        "operation_pins": {**detail.get("operation_pins", {}), choice.key: pin},
        "default_issues": [
            v for v in detail.get("default_issues", []) if v.get("ref") != choice.key
        ],
    }
