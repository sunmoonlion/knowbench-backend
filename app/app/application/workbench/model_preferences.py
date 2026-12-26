"""Use the same set of authorized connections to display and validate role selections."""

from __future__ import annotations

import json
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.reviewer_choices import ReviewerChoices
from app.application.workbench.turn_models import usable_on_sandbox
from app.domain.workbench.ai_roles import DEFAULT_MODEL, REVIEWER, ROLES, role_models
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.projects import approval_policy
from app.domain.workbench.review_routes import ModelConnection


class PreferenceChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: UUID
    revision: int = Field(strict=True, ge=0)
    basis: str = Field(pattern=r"^[a-f0-9]{64}$")
    role_bindings: dict[str, ModelConnection | None] = Field(
        default_factory=dict, max_length=len(ROLES)
    )
    approval_policy: Literal["untrusted", "on-request", "never"] | None = None

    @model_validator(mode="after")
    def known_changes(self) -> PreferenceChange:
        if set(self.role_bindings) - set(ROLES):
            raise ValueError("Unknown AI role")
        if not self.role_bindings and not self.approval_policy:
            raise ValueError("Select a role or a native approval policy")
        if "approval_policy" in self.model_fields_set and self.approval_policy is None:
            raise ValueError("A native approval policy cannot be null")
        return self


class AccountConflict(StaleStateVersion):
    code = "role_account_conflict"


def validate_selection(
    pins: dict[str, dict[str, Any]], options: list[dict[str, Any]]
) -> None:
    accounts = {}
    for role, pin in pins.items():
        kind = "review" if role == REVIEWER.id else "sandbox"
        if not any(
            option[kind] and all(option[k] == v for k, v in pin.items())
            for option in options
        ):
            raise StaleStateVersion(f"Unavailable connection for {role}")
        if role != REVIEWER.id:
            accounts[role] = pin["credential_id"]
    if len(set(accounts.values())) > 1:
        details = ", ".join(
            f"{role} ({key[-6:]})" for role, key in sorted(accounts.items())
        )
        raise AccountConflict("Use a single sandbox account for " + details)


async def model_settings(
    repo: WorkbenchStore, owner: str, policy: ReviewerChoices
) -> dict[str, Any]:
    prefs = await repo.get_prefs(owner)
    pins = dict(prefs["role_bindings"])
    if prefs["reviewer"]:
        pins[REVIEWER.id] = prefs["reviewer"]
    rows = await repo.list_credentials(owner)
    names = {str(c["id"]): c["connection_name"] or c["provider"] for c in rows}
    sandbox = await repo.current_sandbox(owner)
    sid = str(sandbox["id"]) if sandbox else None
    review = await policy.choices(repo, owner, sandbox=sid) if rows else {"options": []}
    reviewers = [o["pin"] for o in review["options"] if o["quote"]]
    options = []
    for c in rows:
        if c["status"] != "active" or (c["sandbox_id"] and str(c["sandbox_id"]) != sid):
            continue
        cid = str(c["id"])
        for model in c["model_names"]:
            pin = {"credential_id": cid, "provider": c["provider"], "model": model}
            ready = (
                usable_on_sandbox(c, sandbox)
                if sandbox
                else c["provider"] == DEFAULT_MODEL.provider
            )
            if ready or pin in reviewers:
                options.append(
                    {
                        **pin,
                        "connection_name": names[cid],
                        "sandbox": ready,
                        "review": pin in reviewers,
                    }
                )
    bindings = role_models()
    for binding in bindings:
        pin = pins.get(binding["ai_role"])
        if pin:
            binding.update(
                pin, connection_name=names.get(pin["credential_id"], pin["provider"])
            )
    # Compare the effective choices, not just a user's last edit. Mounts, price
    # versions and account revisions can change independently of the preferences.
    state: dict[str, Any] = dict(
        contract_version=2,
        revision=prefs["revision"],
        model=DEFAULT_MODEL.model,
        role_models=bindings,
        model_options=options,
        approval_policy=approval_policy(prefs["approval_policy"]),
    )
    facts = [
        owner,
        state,
        sid,
        str(sandbox["model_credential_id"]) if sandbox else None,
        [(str(c["id"]), c["revision"]) for c in rows],
        review["options"],
    ]
    state["basis"] = sha256(
        json.dumps(facts, sort_keys=True, default=str).encode()
    ).hexdigest()
    return state


async def apply_preferences(
    repo: WorkbenchStore, owner: str, policy: ReviewerChoices, change: PreferenceChange
) -> dict[str, Any]:
    async with repo.transaction():
        await repo.lock_preferences(owner)
        view = await model_settings(repo, owner, policy)
        if (change.revision, change.basis) != (view["revision"], view["basis"]):
            raise StaleStateVersion("Check the latest role choices and sandbox")
        pins = {
            row["ai_role"]: {k: row[k] for k in ("credential_id", "provider", "model")}
            for row in view["role_models"]
            if row.get("credential_id")
        }
        for role, choice in change.role_bindings.items():
            if choice:
                pins[role] = choice.model_dump(mode="json")
            else:
                pins.pop(role, None)
        validate_selection(pins, view["model_options"])
        for key in sorted({p["credential_id"] for p in pins.values()}):
            if not await repo.lock_active_credential(owner, key):
                raise StaleStateVersion("Model connection unavailable")
        reviewer = pins.pop(REVIEWER.id, None)
        receipt = await repo.record_preferences(
            owner,
            operation=change.operation,
            expected_revision=change.revision,
            policy=change.approval_policy or view["approval_policy"],
            bindings=pins,
            reviewer=reviewer,
        )
        return {
            "preferences": await model_settings(repo, owner, policy),
            "receipt": receipt,
        }
