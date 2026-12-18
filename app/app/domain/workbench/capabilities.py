"""User capability contracts. Registration, selection and execution are distinct."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.method_capabilities import McpRequirement


def disabled_mcp_config() -> dict[str, Any]:
    """Codex validates transport even for disabled servers; never connect here."""
    return {
        "mcp_servers.sunmoon_capabilities": {
            "enabled": False,
            "url": "http://127.0.0.1:9",
            "enabled_tools": [],
            "http_headers": {},
            "required": False,
        }
    }


class CapabilityError(WorkbenchError):
    code = "capability_unavailable"
    http_status = 409


class ScriptInputNotSent(CapabilityError):
    """The input connection failed before any script bytes were sent."""


class ScriptNotProvisioned(CapabilityError):
    """The first preparation attempt definitively ended before creating a Job."""

    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


class CapabilityReauthRequired(CapabilityError):
    code = "capability_reauth_required"


class DifferentAccount(CapabilityReauthRequired):
    code = "capability_different_account"


class CapabilityOutcomeUnknown(CapabilityError):
    """Dispatch may have happened, but no authoritative result was received."""

    code = "capability_outcome_unknown"


class CapabilityAuthOutcomeUnknown(CapabilityOutcomeUnknown):
    """The dispatched operation was rejected at the authentication boundary."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConnectionCreate(Strict):
    operation_id: UUID
    name: str = Field(min_length=1, max_length=100)
    service_id: UUID
    service_revision: int = Field(strict=True, ge=1)
    account_label: str | None = Field(default=None, min_length=1, max_length=100)
    auth: Literal["bearer", "none"]
    token: str | None = Field(
        default=None, min_length=1, max_length=4096, repr=False, pattern=r"^[!-~]+$"
    )

    @model_validator(mode="after")
    def authentication(self):
        if (self.auth == "bearer") != (self.token is not None):
            raise ValueError(
                "Credential does not match the selected authentication type"
            )
        return self


class SkillAction(Strict):
    revision: int = Field(ge=1)
    action: Literal[
        "enable",
        "disable",
        "remove",
    ]


class ConnectionRenew(Strict):
    operation_id: UUID
    revision: int = Field(ge=1, strict=True)
    token: str = Field(min_length=1, max_length=4096, repr=False, pattern=r"^[!-~]+$")


class SkillCreate(Strict):
    request_id: str = Field(min_length=8, max_length=128)
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    description: str = Field(min_length=1, max_length=1000)
    version: str = Field(min_length=1, max_length=50)
    content: str = Field(min_length=1, max_length=64000)
    dependencies: list[str] = Field(default_factory=list, max_length=30)
    tool_requirements: list[McpRequirement] = Field(
        default_factory=list, max_length=30, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def valid_content(self):
        if len(self.content.encode()) > 65536 or "\x00" in self.content:
            raise ValueError("SKILL.md exceeds 64 KiB or contains NUL")
        if not self.content.strip():
            raise ValueError("empty skill")
        if len(set(self.dependencies)) != len(self.dependencies):
            raise ValueError("duplicate dependency")
        return self


class DiscoverySettings(Strict):
    revision: int = Field(ge=0, strict=True)
    chat: bool = Field(strict=True)
    work: bool = Field(strict=True)


class DiscoveryUpdate(DiscoverySettings):
    operation_id: UUID


def skill_snapshot(asset):
    detail = asset["detail"]
    return {
        "version": detail["version"],
        "digest": detail["digest"],
        "revision": asset["revision"],
    }


class SelectionPut(Strict):
    revision: int = Field(ge=0)
    tools: list[str] = Field(default_factory=list, max_length=50)
    skill_revisions: dict[UUID, int] = Field(default_factory=dict, max_length=100)
    formal_methods: tuple[MethodRef, ...] = Field(default=(), max_length=20)
    purpose: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def unique(self):
        if len({ref.method_id for ref in self.formal_methods}) != len(
            self.formal_methods
        ):
            raise ValueError("Select one exact version per formal method")
        if len(set(self.tools)) != len(self.tools):
            raise ValueError("duplicate selection")
        if any(v < 1 for v in self.skill_revisions.values()):
            raise ValueError("Select exact Skill revisions")
        return self


class ActionDecision(Strict):
    interaction_id: UUID | None = None
    answer_id: UUID | None = None
    target_state_version: int | None = Field(default=None, strict=True, ge=0)
    remember_read: bool = Field(default=False, strict=True)

    decision: Literal["accept", "decline"]
    token: str = Field(min_length=16, max_length=256, repr=False)
    subject_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def connection_prefix(connection_id: str) -> str:
    return "c_" + connection_id.replace("-", "") + "_"


def tool_key(connection_id: str, name: str) -> str:
    return (
        connection_prefix(connection_id)
        + hashlib.sha256(name.encode()).hexdigest()[:16]
    )


def require_open_protocol(protocol: str | None, name: str = "") -> None:
    """Old external-agent bindings are evidence only, including in frozen plans."""
    if protocol in ("a2a", "formal_a2a") or name in LEGACY_AGENT_OPERATIONS:
        raise CapabilityError(
            "External delegation is closed. Use the original call history."
        )


LEGACY_AGENT_OPERATIONS = frozenset(
    ("a2a_submit_task", "a2a_get_task", "a2a_cancel_task", "a2a_reconcile_task")
)


def external_account(asset: dict) -> bool:
    return (asset.get("detail", {}).get("oauth") or {}).get("protocol") == "a2a"


def public_asset(asset: dict) -> dict:
    public = {
        k: v
        for k, v in asset.items()
        if k
        not in {
            "credential_ref",
            "request_id",
            "request_digest",
            "owner_actor_id",
            "mcp_sync",
        }
    }

    if asset["kind"] == "connection":
        public["detail"] = {
            **{k: v for k, v in asset["detail"].items() if k != "bearer_subject"},
            "bearer_verified": bool(asset["detail"].get("bearer_subject")),
            "tools": [
                {**t, "key": tool_key(asset["id"], t["name"])}
                for t in asset["detail"].get("tools", [])
                if not external_account(asset)
            ],
        }
    return public


def default_selection(
    assets: list[dict], kind: str, settings: DiscoverySettings, operations
) -> dict:
    """Freeze defaults once, when the conversation is created."""
    tools, bindings, issues = operations
    discover = (kind == "chat" and settings.chat) or (kind == "work" and settings.work)
    skills = {
        a["id"]: skill_snapshot(a)
        for a in assets
        if discover and a["kind"] == "skill" and a["status"] == "active"
    }
    return {
        "tools": tools,
        "skills": list(skills),
        "skill_snapshot": skills,
        "skill_mode": "auto" if discover else "explicit",
        "purpose": "",
        "default_issues": issues,
        "bindings": bindings | {k: v["revision"] for k, v in skills.items()},
    }
