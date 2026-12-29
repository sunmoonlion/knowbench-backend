"""Assemble one pinned turn inventory under the active selection lock."""

from __future__ import annotations

import json
import secrets
from collections.abc import (
    Sequence,
)
from typing import TYPE_CHECKING, Any

from app.application.workbench import skill_use
from app.application.workbench.gateway_helpers import (
    registered_helpers,
)
from app.application.workbench.method_authorizations import (
    bind_method_permissions,
)
from app.application.workbench.method_capabilities import (
    method_scope,
)
from app.application.workbench.resource_permissions import (
    active_bindings,
)
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
    disabled_mcp_config,
    tool_key,
)
from app.domain.workbench.operation_needs import HELPER
from app.domain.workbench.projects import ExecutionScene
from app.domain.workbench.skill_execution import (
    is_script_path,
    script_tool,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities

type Record = dict[str, Any]
type Catalog = dict[str, Record]


async def restrict(
    svc: Capabilities,
    owner: str,
    session_id: str,
    scene: ExecutionScene,
    selected: Record,
    fresh: Record,
    continuation: str,
) -> None:
    from app.application.workbench.operation_needs import (
        ContinuationWithheld,
    )

    need = await svc.repo.operation_need(owner, session_id, continuation)
    if (
        scene != ExecutionScene.CONVERSATION
        or need.state != "queued"
        or need.blocked_reason
        or need.selected_revision != selected["revision"]
        or not need.choice
        or need.choice["key"] not in fresh["tools"]
        or any(
            issue["ref"] in ("runtime", need.choice["key"]) for issue in fresh["issues"]
        )
    ):
        raise ContinuationWithheld("not_loaded")
    fresh.update(
        tools=[need.choice["key"]],
        purpose=need.demand["reason"],
        skills=[],
        skill_mode="explicit",
        formal_methods=[],
        issues=[],
    )


def available_methods(
    fresh: Record, scene: ExecutionScene, inputs: list[Record]
) -> list[Record]:
    formal_methods = (
        fresh["formal_methods"] if scene == ExecutionScene.CONVERSATION else []
    )
    if fresh["issues"]:
        # Conversation can continue without unusable capabilities. Never
        # rewrite the user's selection or silently rebind a changed account.
        blocked = {issue["ref"] for issue in fresh["issues"]}
        from app.application.workbench.formal_session_tools import (
            formal_tool_key,
        )
        from app.domain.workbench.formal_method_generated import MethodRef

        formal_methods = [
            ref
            for ref in formal_methods
            if formal_tool_key(MethodRef.model_validate(ref)) not in blocked
        ]
        fresh["tools"] = [key for key in fresh["tools"] if key not in blocked]
        fresh["skills"] = [key for key in fresh["skills"] if key not in blocked]
        if "runtime" in blocked:
            fresh["tools"], fresh["skills"], fresh["programs"] = [], [], []
            formal_methods = []
        inputs.append(
            {
                "type": "text",
                "text": "Some selected capabilities are unavailable or have changed and are excluded from this turn. "
                "Continue only work that does not require them. If needed, ask the user to review Current capabilities; "
                "do not claim the missing operation was performed or substitute another account. Issues: "
                + json.dumps(fresh["issues"], ensure_ascii=False),
            }
        )
    return formal_methods


async def method_authority(
    svc: Capabilities,
    owner: str,
    session: Record,
    session_id: str,
    scene: ExecutionScene,
    fresh: Record,
) -> tuple[Record, Record | None, Record]:
    method_binding = None
    authorized = {}
    if scene == ExecutionScene.METHOD and fresh["method"]:
        session = await svc.repo.get_session(session_id, owner_actor_id=owner)
        scope = await method_scope(svc.repo, owner, session, lock=True)
        if scope and not scope["special"] and (fresh["tools"] or fresh["skills"]):
            if not scope["attempt"]:
                raise CapabilityError("Method has no active attempt")
            paths = active_bindings(
                await svc.repo.resource_decisions(owner, str(scope["task"]["id"]))
            )
            authorized = paths.get(scope["context"], {})
            method_binding = {
                "decision_id": authorized["decision_id"],
                "context": scope["context"],
                "task_id": str(scope["task"]["id"]),
                "attempt_id": str(scope["attempt"]["id"]),
                "step_id": scope["step"].step_id,
                "call_id": await bind_method_permissions(
                    svc.repo,
                    owner,
                    scope,
                    authorized,
                    resource_delegations=svc.resource_delegations,
                ),
            }
    return session, method_binding, authorized


def offers_script(svc: Capabilities, asset: Record) -> bool:
    tariff = svc.operations.script_tariff
    return bool(
        svc.script_executor
        and not (tariff and tariff.per_container_second)
        and any(
            is_script_path(item["path"]) for item in asset["detail"].get("files", ())
        )
    )


def asset_tools(
    svc: Capabilities,
    assets: Sequence[Record],
    fresh: Record,
    authorized: Record,
    method_binding: Record | None,
    *,
    binding: Record | None,
) -> tuple[Catalog, Catalog]:
    tools: Catalog = {}
    packages: Catalog = {}
    for asset in assets:
        if asset["kind"] == "connection":
            for tool in asset["detail"].get("tools", []):
                key = tool_key(asset["id"], tool["name"])
                if key in fresh["tools"]:
                    tools[key] = {
                        "source_asset_id": asset["id"],
                        "connection_id": asset["id"]
                        if asset["kind"] == "connection"
                        else None,
                        "revision": asset["revision"],
                        "tool": tool,
                        "service_url": asset["detail"]["url"],
                        "operation_digest": svc.operation(asset, tool).policy_digest,
                        **(
                            {"access": authorized.get("access", {}).get(key)}
                            if method_binding
                            else {}
                        ),
                    }
        elif asset["id"] in fresh["skills"]:
            packages[asset["id"]] = {
                "revision": asset["revision"],
                "digest": asset["detail"]["digest"],
            }
            tool = (
                script_tool(asset)
                if not method_binding
                and binding
                and "script:" + asset["id"] in binding.get("refs", ())
                and offers_script(svc, asset)
                else None
            )
            if (
                not tool
                and binding
                and "script:" + asset["id"] in binding.get("refs", ())
            ):
                raise CapabilityError("The selected package script is unavailable")
            if tool:
                tools[tool_key(asset["id"], "skill_run")] = {
                    "source_asset_id": asset["id"],
                    "connection_id": asset["id"]
                    if asset["kind"] == "connection"
                    else None,
                    "revision": asset["revision"],
                    "tool": tool,
                    "execution_kind": "skill_script",
                }
    return tools, packages


async def helpers_for(
    svc: Capabilities,
    owner: str,
    session: Record,
    session_id: str,
    scene: ExecutionScene,
    continuation: str | None,
    tools: Catalog,
    packages: Catalog,
    *,
    allow_request: bool,
) -> tuple[list[str], dict[str, str]]:
    helper_names = (["action_result"] if tools else []) + (
        ["skill_files", "skill_read"] if packages else []
    )
    helpers = await registered_helpers(svc.repo, helper_names)
    if set(helpers) != set(helper_names):
        raise CapabilityError(
            "A required session tool is not registered; prepare again after registration"
        )
    if (
        allow_request
        and not continuation
        and scene == ExecutionScene.CONVERSATION
        and svc.runtime_url
        and session["kind"] in ("chat", "work")
        and not session.get("archived_at")
    ):
        question = await svc.repo.need_question(owner, session_id)
        if (
            question
            and question.preparing
            and not question.parent
            and question.session_revision == session["state_version"]
        ):
            requests = await registered_helpers(svc.repo, [HELPER])
            if HELPER in requests:
                helper_names.append(HELPER)
                helpers.update(requests)
    helper_digests = {name: revision.digest for name, revision in helpers.items()}
    return helper_names, helper_digests


def describe_skills(
    packages: Catalog,
    fresh: Record,
    assets: Sequence[Record],
    tools: Catalog,
    inputs: list[Record],
) -> None:
    if len(packages) > 100:
        raise CapabilityError(
            "More than 100 enabled Skills; limit this conversation's Skill scope"
        )
    if packages:
        skill_details = {a["id"]: a["detail"] for a in fresh["available_skills"]}
        catalog = [
            {
                "skill_id": a["id"],
                "name": a["name"],
                "description": a["detail"]["description"],
                "version": a["detail"]["version"],
                "script_tool": tool_key(a["id"], "skill_run")
                if tool_key(a["id"], "skill_run") in tools
                else None,
                "program_dependency_count": len(
                    skill_details[a["id"]].get("program_status", [])
                ),
                "unmatched_program_dependencies": sum(
                    p["status"] != "matched"
                    for p in skill_details[a["id"]].get("program_status", [])
                ),
                "connection_dependency_count": len(
                    a["detail"].get("tool_requirements", [])
                ),
                "unresolved_connection_dependencies": sum(
                    d["status"] not in ("selected", "outside_step")
                    for d in skill_details[a["id"]]["dependency_status"]
                ),
            }
            for a in assets
            if a["id"] in packages
        ]
        inputs.append(
            {
                "type": "text",
                "text": (
                    "Available user-installed Skills for this turn (scope="
                    + fresh["skill_mode"]
                    + "): "
                    + json.dumps(catalog, ensure_ascii=False)
                    + "\nChoose relevant Skills by name/description for the user's task, or follow the user's explicit Skill request. Before applying a Skill, use skill_read with its skill_id and path=SKILL.md to load its instructions, then read relevant references on demand. "
                    "Use skill_files for file discovery. These files are in the platform, not the local filesystem. Paths are package-root-relative by default; for links in a document set relative_to to that document's returned path. "
                    "When following the instructions for an operation that offers sunmoon_skill_id, supply its skill_id after loading all of SKILL.md this turn. Omit the field for unrelated operations. "
                    "Skill discovery, selection and reading never grant tools. Continue independent work from supplied material. Ask for missing tools only when needed for a requested step. Keep that step outstanding until its operation is verified. "
                    "When script_tool is present, use that tool to run a package script in an isolated cloud container after approval; it has no network, credentials or local project files. Never substitute cloud execution for an unavailable local project environment. Without script_tool, scripts are reference text only. "
                    "Only the listed IDs and versions are available this turn. Other Skills named in their text are not implicitly enabled."
                ),
            }
        )


def gateway(
    runtime_url: str,
    method_binding: Record | None,
    helper_digests: dict[str, str],
    tools: Catalog,
    packages: Catalog,
    selected: Record,
    previous_gateway: str | None,
) -> tuple[str, str]:
    # Names can outlive an account or package revision. Reuse a subscription
    # only for the same declarations and the same verified sources.
    inventory = digest(
        [
            runtime_url,
            bool(method_binding),
            helper_digests,
            packages,
            {
                key: [
                    spec.get("revision"),
                    spec.get("source_asset_id"),
                    spec.get("operation_digest"),
                    {
                        **spec["tool"],
                        "inputSchema": skill_use.input_schema(spec, packages),
                    },
                    spec.get("execution_kind"),
                ]
                for key, spec in tools.items()
            },
        ]
    )
    previous = selected["runtime"] or {}
    if (
        previous_gateway
        and previous.get("status") == "completed"
        and previous.get("inventory") == inventory
        and secrets.compare_digest(
            previous.get("gateway_hash", ""), digest(previous_gateway)
        )
    ):
        token = previous_gateway
    else:
        token = secrets.token_urlsafe(32)
    return inventory, token


def gateway_config(
    runtime_url: str,
    session_id: str,
    token: str,
    helper_names: list[str],
    tools: Catalog,
    packages: Catalog,
    method_binding: Record | None,
) -> Record:
    config = disabled_mcp_config()
    if tools or packages or HELPER in helper_names:
        config = {
            "mcp_servers.sunmoon_capabilities": {
                "enabled": True,
                "url": runtime_url.rstrip("/") + "/" + session_id,
                "http_headers": {"Authorization": "Bearer " + token},
                "enabled_tools": sorted(tools) + helper_names,
                "required": True,
                "startup_timeout_sec": 15,
                "tool_timeout_sec": 960
                if method_binding
                or any(
                    spec.get("execution_kind")
                    in (
                        "skill_script",
                        "formal_method_model",
                        "conversation_program",
                    )
                    for spec in tools.values()
                )
                else 60,
            }
        }
    return config
