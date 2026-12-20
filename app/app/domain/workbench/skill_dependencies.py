"""Portable tool needs and owned account choices; discovery never grants access."""

from typing import Literal

from pydantic import Field, field_validator

from app.domain.workbench.capabilities import (
    CapabilityError,
    Strict,
    external_account,
    public_asset,
    tool_key,
)
from app.domain.workbench.method_capabilities import McpRequirement
from app.domain.workbench.operation_defaults import reviewed_operation
from app.domain.workbench.skill_programs import SkillPrograms
from app.domain.workbench.skill_suggestions import SuggestionEvidence
from app.domain.workbench.tool_operations import McpOperation, OperationCatalog


class SkillOperationRequirement(McpRequirement):
    """Portable package metadata. An account and the provenance cannot be supplied here."""

    purpose: str | None = Field(
        default=None, min_length=1, max_length=300, exclude_if=lambda v: v is None
    )
    descriptor_digest: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )

    @field_validator("purpose", "name")
    @classmethod
    def valid_text(cls, value):
        if value is not None and (
            not value.strip() or "\x00" in value or value != value.strip()
        ):
            raise ValueError("Use nonempty, trimmed Skill requirement text")
        return value


Origin = Literal["declared", "confirmed", "unverified"]


class EditionRequirement(SkillOperationRequirement):
    origin: Origin
    suggestion: SuggestionEvidence | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class DependencyCandidate(Strict):
    key: str
    connection_id: str
    connection_name: str
    account_label: str
    status: str


class SkillDependency(Strict):
    service_url: str
    tool_name: str
    origin: Origin
    purpose: str | None
    descriptor_digest: str | None
    status: Literal[
        "available",
        "selected",
        "selection_required",
        "outside_step",
        "connection_required",
        "connection_inactive",
    ]
    candidates: list[DependencyCandidate]


def _operation_fields(policy: McpOperation, schema: dict) -> dict:
    """Disclose possible input names only. Neither account values nor schema samples are terms."""
    properties = schema.get("properties", {})
    names = sorted(k for k in properties if 0 < len(k) <= 128 and k.isprintable())[:100]
    return {
        "effect": policy.effect,
        "argument_fields": names,
        "open_arguments": (
            len(names) != len(properties)
            or schema.get("additionalProperties") is not False
            or bool(schema.get("patternProperties"))
            or "$ref" in schema
        ),
        "resource_fields": [
            {"role": r.resource_role, "path": list(r.argument_path)}
            for r in policy.resources
        ],
        "attachment_field": policy.inline_attachments_field,
        **policy.lookup_terms(),
    }


class SkillOperations:
    """Index one owner-scoped snapshot. Matching never selects or authorizes an account."""

    def __init__(self, catalog: OperationCatalog, assets: list[dict]):
        self.by_tool: dict[str, tuple[dict, dict]] = {}
        self.policies: dict[str, McpOperation] = {}
        self._keys: dict[tuple[str, str], list[str]] = {}
        for asset in assets:
            if asset["kind"] != "connection" or external_account(asset):
                continue
            detail = asset["detail"]
            for tool in detail.get("tools", []):
                key = tool_key(asset["id"], tool["name"])
                self.by_tool[key] = asset, tool
                self._keys.setdefault((detail["url"], tool["name"]), []).append(key)
                if asset["status"] != "active":
                    continue
                try:
                    self.policies[key] = reviewed_operation(catalog, asset, tool)
                except CapabilityError:
                    # Keep the account visible for repair. Never use its old contract.
                    continue

    def active_tools(self):
        for key in self.policies:
            yield self.by_tool[key]

    def options(self) -> list[dict]:
        options = {}
        for key, policy in self.policies.items():
            asset, tool = self.by_tool[key]
            url = asset["detail"]["url"]
            identity = (url, tool["name"])
            if identity not in options:
                options[identity] = {
                    "url": url,
                    "name": tool["name"],
                    "service": asset["name"],
                    "descriptor_digest": policy.descriptor_digest,
                    **_operation_fields(policy, tool["inputSchema"]),
                }
        return list(options.values())

    def dependencies(
        self,
        asset: dict,
        selected_tools=None,
        *,
        allowed: frozenset[tuple[str, str]] | None = None,
    ) -> list[dict]:
        results = []
        for requirement in asset["detail"].get("tool_requirements", []):
            url, name = requirement["url"], requirement["name"]
            connection = requirement.get("connection_id")
            pin = requirement.get("descriptor_digest")
            candidates = []
            outside = allowed is not None and (url, name) not in allowed
            for key in () if outside else self._keys.get((url, name), []):
                account, _ = self.by_tool[key]
                if connection is not None and account["id"] != connection:
                    continue
                state = account["status"]
                if state == "active":
                    policy = self.policies.get(key)
                    if policy is None:
                        state = "operation_unavailable"
                    elif pin and policy.descriptor_digest != pin:
                        state = "contract_changed"
                candidates.append(
                    {
                        "key": key,
                        "connection_id": account["id"],
                        "connection_name": account["name"],
                        "account_label": account["detail"]["account_label"],
                        "status": state,
                    }
                )
            active = [c for c in candidates if c["status"] == "active"]
            if outside:
                status = "outside_step"
            elif not candidates:
                status = "connection_required"
            elif not active:
                status = "connection_inactive"
            elif selected_tools is None:
                status = "available"
            elif any(c["key"] in selected_tools for c in active):
                status = "selected"
            else:
                status = "selection_required"
            results.append(
                {
                    "service_url": url,
                    "origin": requirement["origin"],
                    "purpose": requirement.get("purpose"),
                    "descriptor_digest": pin,
                    "tool_name": name,
                    "status": status,
                    "candidates": candidates,
                }
            )
        return results

    def missing_for_step(
        self, asset: dict, selected_tools, allowed: frozenset[tuple[str, str]]
    ) -> bool:
        return any(
            d["status"] not in ("selected", "outside_step")
            for d in self.dependencies(asset, selected_tools, allowed=allowed)
        )

    def public_asset(
        self, asset: dict, *, programs: SkillPrograms, selected_tools=None, allowed=None
    ) -> dict:
        result = public_asset(asset)
        if asset["kind"] == "skill":
            result["detail"] = {
                **result["detail"],
                "dependency_status": self.dependencies(
                    asset, selected_tools, allowed=allowed
                ),
            }
            if asset["detail"].get("program_requirements"):
                result["detail"]["program_status"] = programs.matches(asset["detail"])
        return result
