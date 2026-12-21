"""Defaults remember choices for future sessions. They grant no execution authority."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.workbench.capabilities import (
    SESSION_TOOL_LIMIT,
    CapabilityError,
    Strict,
    digest,
    external_account,
    tool_key,
)
from app.domain.workbench.tool_registry import (
    ToolRegistration,
    connection_source,
    operation_held,
)

Mode = Literal["chat", "work"]
Key = Annotated[str, Field(pattern=r"^c_[a-f0-9]{32}_[a-f0-9]{16}$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class DefaultChange(Strict):
    operation_id: UUID
    revision: int = Field(ge=0, strict=True)
    asset_revision: int = Field(ge=1, strict=True)
    basis: Digest
    chat: list[Key] = Field(max_length=SESSION_TOOL_LIMIT)
    work: list[Key] = Field(max_length=SESSION_TOOL_LIMIT)

    @model_validator(mode="after")
    def distinct(self):
        for keys in (self.chat, self.work):
            if len(set(keys)) != len(keys):
                raise ValueError("Choose each operation once")
        return self


class DefaultOption(Strict):
    key: Key
    name: str
    available: bool


class ModeChoices(Strict):
    selected: list[Key]
    unavailable: list[str]
    remaining: int = Field(ge=0, le=SESSION_TOOL_LIMIT)


class OperationDefaults(Strict):
    connection_id: UUID
    asset_revision: int
    revision: int
    reason: Literal["unset", "legacy", "inactive", "renewed", "saved"]
    basis: Digest
    options: list[DefaultOption]
    chat: ModeChoices
    work: ModeChoices


class DefaultReceipt(Strict):
    connection_id: UUID
    revision: int
    operation_id: UUID


def reviewed_operation(catalog, asset, tool):
    if operation_held(asset, tool["name"]):
        raise CapabilityError("Check this operation before using it")
    policy = catalog.require(
        ToolRegistration.discover(
            connection_source(asset), asset["detail"]["url"], tool
        )
    )
    policy.require_location(asset["detail"])
    return policy


def operation_pin(asset, policy):
    """Bind a choice to an account and the reviewed policy across listing refreshes."""
    detail = asset["detail"]
    oauth = detail.get("oauth") or {}
    # A bearer replacement explicitly clears this connection's preferences.
    # The account label is display text, never an identity.
    account = digest(
        [
            asset["id"],
            detail["url"],
            detail["auth"],
            oauth.get("provider_id"),
            oauth.get("issuer"),
            oauth.get("account_id"),
        ]
    )
    return digest([account, policy.descriptor_digest, policy.policy_digest])


def selection_proof(key, asset, pin):
    """A page can confirm only the exact operation it saw at this revision."""
    return digest([key, asset["revision"], asset["detail"].get("paired"), pin])


def options(catalog, asset):
    detail = asset["detail"]
    entries = {}
    for tool in detail.get("tools", []):
        name = tool["name"]
        key = tool_key(asset["id"], name)
        pin = None
        if asset["status"] == "active" and not external_account(asset):
            try:
                policy = reviewed_operation(catalog, asset, tool)
            except CapabilityError:
                pass
            else:
                if not policy.lookup:
                    pin = operation_pin(asset, policy)
        entries[key] = {"key": key, "name": name, "pin": pin}
    return entries


def valid_choices(saved, entries, mode):
    valid = []
    missing = []
    for prior in saved.get(mode, []):
        key = prior["key"]
        if entries.get(key) == prior and prior.get("pin"):
            valid.append(key)
        else:
            missing.append(prior["name"])
    return valid, missing


def present(catalog, asset, records):
    selected = records.get(asset["id"], {})
    entries = options(catalog, asset)
    modes = {}
    for mode in ("chat", "work"):
        other = sum(
            len(row["choices"].get(mode, []))
            for key, row in records.items()
            if key != asset["id"]
        )
        valid, missing = valid_choices(selected.get("choices", {}), entries, mode)
        modes[mode] = ModeChoices(
            selected=valid,
            unavailable=missing,
            remaining=max(0, SESSION_TOOL_LIMIT - other),
        )
    return OperationDefaults(
        connection_id=UUID(str(asset["id"])),
        asset_revision=asset["revision"],
        revision=selected.get("revision", 0),
        reason=selected.get("reason", "unset"),
        basis=digest([asset["id"], asset["revision"], entries]),
        options=[
            DefaultOption(key=k, name=v["name"], available=bool(v["pin"]))
            for k, v in entries.items()
        ],
        **modes,
    ), entries


def initial_operations(catalog, assets, records, mode):
    pins = {}
    issues = []
    bindings = {}
    if mode not in ("chat", "work"):
        return pins, bindings, issues
    by_id = {
        a["id"]: a
        for a in assets
        if a["kind"] == "connection" and not external_account(a)
    }
    for key, row in records.items():
        if not row["choices"].get(mode):
            continue
        asset = by_id.get(key)
        eligible = options(catalog, asset) if asset else {}
        allowed, missing = valid_choices(row["choices"], eligible, mode)
        if missing:
            issues.append({"ref": key, "code": "default_operation_changed"})
        if asset and allowed:
            bindings[key] = asset["revision"]
            pins.update({k: eligible[k]["pin"] for k in allowed})
    if len(pins) > SESSION_TOOL_LIMIT:
        return {}, {}, [{"ref": "tools", "code": "default_limit"}]
    return pins, bindings, issues
