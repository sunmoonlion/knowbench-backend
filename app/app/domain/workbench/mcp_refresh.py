"""A complete, account-scoped listing is the only evidence for removal."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.domain.workbench.capabilities import CapabilityError, Strict, digest
from app.domain.workbench.tool_registry import ToolRegistration

# One authenticated listing. These are discovery budgets, never a prompt budget.
MAX_LISTING_TOOLS = 2048
MAX_LISTING_PAGES = 128
MAX_LISTING_BYTES = 8 * 1024 * 1024


class RefreshRequest(Strict):
    operation_id: UUID
    revision: int = Field(strict=True, ge=1)


class OperationChange(Strict):
    name: str
    kind: Literal["added", "removed", "changed"]
    fields: list[Literal["description", "inputSchema", "outputSchema", "policy"]]
    previous: str | None
    current: str | None


RefreshStatus = Literal["fetching", "incomplete", "complete", "unknown", "stale"]


class RefreshReceipt(Strict):
    connection_id: UUID
    discovery_id: UUID
    revision: int
    publication_revision: int | None
    status: RefreshStatus
    last_checked_at: datetime | None
    finished_at: datetime | None
    changes: list[OperationChange]
    held: list[str]
    unread: bool


def fingerprint(tools):
    return digest(sorted(tools, key=lambda tool: tool["name"]))


def change_set(asset, tools, catalog, *, complete):
    """Carry a prior hold until reviewed. A later identical list cannot lift it."""
    old = {t["name"]: t for t in asset["detail"]["tools"]}
    new = {t["name"]: t for t in tools}
    sync = asset.get("mcp_sync", {})
    previous = sync.get("continuity", {})
    held = set(sync.get("held", []))
    continuity = {}
    changes = []
    for name in sorted(old.keys() | new.keys() if complete else new.keys()):
        before = old.get(name)
        current = new.get(name)
        prior = previous.get(name, {})
        policy = None
        if current:
            try:
                policy = catalog.require(
                    ToolRegistration.discover("mcp", asset["detail"]["url"], current)
                ).policy_digest
            except CapabilityError:
                pass
        fields = []
        if before and current:
            fields = [
                k
                for k in ("description", "inputSchema", "outputSchema")
                if digest(before.get(k)) != digest(current.get(k))
            ]
            if prior.get("policy", policy) != policy:
                fields.append("policy")
            if fields:
                held.add(name)
            kind = "changed"
        elif before:
            held.add(name)
            kind = "removed"
        else:
            kind = "added"
        if fields or kind != "changed":
            changes.append(
                dict(
                    name=name,
                    kind=kind,
                    fields=fields,
                    previous=digest(before) if before else None,
                    current=digest(current) if current else None,
                )
            )
        if current:
            start = asset["revision"] + 1
            if before and policy and name not in held:
                start = prior.get("start", asset["revision"])
            continuity[name] = dict(start=start, policy=policy)
    return changes, sorted(held), continuity


def selection_current(asset, name, revision, *, personal):
    if revision == asset["revision"]:
        return True
    if not personal or type(revision) is not int:
        return False
    proof = asset.get("mcp_sync", {}).get("continuity", {}).get(name)
    return bool(
        proof and proof["policy"] and proof["start"] <= revision < asset["revision"]
    )


def summary(asset):
    state = (asset or {}).get("mcp_sync")
    if state:
        return RefreshReceipt.model_validate(
            {key: state[key] for key in RefreshReceipt.model_fields}
        )
    return None


class RefreshPage(Strict):
    items: list[RefreshReceipt]
    before: UUID | None


class AffectedSession(Strict):
    id: UUID
    project_id: UUID | None
    title: str | None
    kind: Literal["chat", "work", "expert"]
    task_id: UUID | None
    operations: list[str]
