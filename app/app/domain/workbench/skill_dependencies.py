"""Portable tool needs and owned account choices; discovery never grants access."""

from typing import Literal

from app.domain.workbench.capabilities import (
    CapabilityError,
    Strict,
    external_account,
    public_asset,
    tool_key,
)
from app.domain.workbench.operation_defaults import reviewed_operation
from app.domain.workbench.tool_operations import McpOperation, OperationCatalog


class DependencyCandidate(Strict):
    key: str
    connection_id: str
    connection_name: str
    account_label: str
    status: str


class SkillDependency(Strict):
    service_url: str
    tool_name: str
    status: Literal[
        "available",
        "selected",
        "selection_required",
        "connection_required",
        "connection_inactive",
    ]
    candidates: list[DependencyCandidate]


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

    def dependencies(self, asset: dict, selected_tools=None) -> list[dict]:
        results = []
        for requirement in asset["detail"].get("tool_requirements", []):
            url, name = requirement["url"], requirement["name"]
            connection = requirement.get("connection_id")
            candidates = []
            for key in self._keys.get((url, name), []):
                account, _ = self.by_tool[key]
                if connection is not None and account["id"] != connection:
                    continue
                state = account["status"]
                if state == "active" and key not in self.policies:
                    state = "operation_unavailable"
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
            if not candidates:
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
                    "tool_name": name,
                    "status": status,
                    "candidates": candidates,
                }
            )
        return results

    def missing(self, asset: dict, selected_tools) -> bool:
        return any(
            d["status"] != "selected" for d in self.dependencies(asset, selected_tools)
        )

    def public_asset(self, asset: dict, selected_tools=None) -> dict:
        result = public_asset(asset)
        if asset["kind"] == "skill":
            result["detail"] = {
                **result["detail"],
                "dependency_status": self.dependencies(asset, selected_tools),
            }
        return result
