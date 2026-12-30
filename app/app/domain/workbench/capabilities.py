"""User capability contracts. Registration, selection and execution are distinct."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.workbench.conversation_programs import ProgramPicks
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_method_generated import MethodRef


def disabled_mcp_config(
    server: Literal[
        "sunmoon_capabilities", "sunmoon_workbench"
    ] = "sunmoon_capabilities",
) -> dict[str, Any]:
    """Codex validates transport even for disabled servers; never connect here."""
    return {
        "mcp_servers." + server: {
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


class ScriptInputUnconfirmed(ConnectionError):
    """Input may already be in use. Only poll this execution."""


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


class PairedTarget(Strict):
    location: Literal["local_browser", "local_desktop"]
    environment_id: UUID
    device_id: UUID


class CloudTarget(Strict):
    location: Literal["cloud_browser"]


class ConnectionCreate(Strict):
    target: PairedTarget | CloudTarget | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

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
        if isinstance(self.target, PairedTarget) and (
            self.auth != "none" or not self.account_label
        ):
            raise ValueError(
                "A local connection requires a visible account marker and no secrets"
            )
        if (self.auth == "bearer") != (self.token is not None):
            raise ValueError(
                "Credential does not match the selected authentication type"
            )
        return self


class ConnectionRenew(Strict):
    operation_id: UUID
    revision: int = Field(ge=1, strict=True)
    token: str = Field(min_length=1, max_length=4096, repr=False, pattern=r"^[!-~]+$")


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


SESSION_TOOL_LIMIT = 50


class SelectionPut(Strict):
    programs: ProgramPicks = ()
    revision: int = Field(ge=0)
    tool_proofs: dict[str, Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]] = Field(
        default_factory=dict, max_length=SESSION_TOOL_LIMIT
    )
    skill_revisions: dict[UUID, int] = Field(default_factory=dict, max_length=100)
    formal_methods: tuple[MethodRef, ...] = Field(default=(), max_length=20)
    purpose: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def unique(self):
        if len({ref.method_id for ref in self.formal_methods}) != len(
            self.formal_methods
        ):
            raise ValueError("Select one exact version per formal method")
        if any(v < 1 for v in self.skill_revisions.values()):
            raise ValueError("Select exact Skill revisions")
        return self


class LinkControl(Strict):
    command: Literal["pause", "resume", "stop", "inspect"]
    generation: int = Field(strict=True, ge=1)
    control_revision: int = Field(strict=True, ge=0)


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


def call_trace(call_id: str) -> str:
    """A diagnostic reference only. Never authorizes a lookup or a retry."""
    return digest(call_id)[:16]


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
    pins, bindings, issues = operations
    discover = (kind == "chat" and settings.chat) or (kind == "work" and settings.work)
    skills = {
        a["id"]: skill_snapshot(a)
        for a in assets
        if discover and a["kind"] == "skill" and a["status"] == "active"
    }
    return {
        "tools": list(pins),
        "operation_pins": pins,
        "skills": list(skills),
        "skill_snapshot": skills,
        "skill_mode": "auto" if discover else "explicit",
        "purpose": "",
        "default_issues": issues,
        "bindings": bindings | {k: v["revision"] for k, v in skills.items()},
    }
