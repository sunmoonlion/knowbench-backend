"""Check active scope, invocation and exact read receipts."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import (
    AsyncIterator,
)
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.application.workbench import (
    skill_use,
)
from app.application.workbench.gateway_helpers import (
    check_output,
    registered_helpers,
)
from app.application.workbench.method_access import check_access
from app.application.workbench.method_capabilities import (
    check_runtime_method,
)
from app.application.workbench.skill_programs import programs_for
from app.application.workbench.tool_invocation import (
    ToolInvocation,
    observation,
    verify_tool_invocation,
)
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
)
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.service_functions import FunctionRevision
from app.domain.workbench.skill_dependencies import SkillOperations
from app.domain.workbench.skill_package import (
    SkillRead,
    resource_metadata,
    resource_result,
)
from app.domain.workbench.states import (
    Wheel,
)
from app.domain.workbench.tool_registry import (
    ToolRegistration,
    check_session_entry,
)
from app.domain.workbench.tool_schema import schema_validator

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class GatewayAccess:
    def __init__(self, services: Capabilities) -> None:
        self.services = services
        self.repo = services.repo

    def runtime_tools(self, runtime: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Do not rediscover revoked policies through an already-prepared scope."""
        available = {}
        for key, spec in runtime.get("tools", {}).items():
            try:
                check_session_entry(key, spec, probe=bool(runtime.get("formal_probe")))
            except CapabilityError:
                continue
            if spec.get("execution_kind") not in (
                "skill_script",
                "conversation_program",
            ):
                try:
                    kind = (
                        (spec.get("registered_source") or {}).get("kind")
                        if runtime.get("formal_probe")
                        else None
                    )
                    registration = ToolRegistration.discover(
                        kind
                        if kind in ("service_function", "registered_script")
                        else self.services.oauth.protocols.get(
                            spec.get("service_url"), "mcp"
                        ),
                        spec.get("service_url", ""),
                        spec.get("implementation_tool", spec["tool"]),
                    )
                    policy = (
                        self.services.operations.formal_policy(registration)
                        if kind == "registered_script"
                        else self.services.operations.require(registration)
                    )
                    if (
                        runtime.get("method")
                        or runtime.get("formal_probe")
                        or spec.get("execution_kind") == "formal_method_model"
                    ):
                        check_access(spec.get("access"), policy)
                except CapabilityError:
                    continue
                if policy.policy_digest != spec.get("operation_digest"):
                    continue
            available[key] = spec
        return available

    async def runtime(self, session_id: str, token: str) -> dict[str, Any]:
        selected = await self.repo.capability_runtime_by_session(session_id)
        runtime = selected["runtime"] if selected else {}
        if (
            not token
            or not selected
            or runtime.get("selection_revision") != selected["revision"]
            or not runtime.get("result_recipient")
            or runtime.get("status") not in ("prepared", "applied")
            or not secrets.compare_digest(
                runtime.get("gateway_hash", ""), digest(token)
            )
            or datetime.fromisoformat(
                runtime.get("expires_at", "1970-01-01T00:00:00+00:00")
            )
            <= datetime.now(UTC)
        ):
            raise Forbidden("Capability execution authorization expired")
        session = await self.repo.get_session(
            session_id, owner_actor_id=selected["owner_actor_id"]
        )
        try:
            if runtime.get("formal_probe"):
                from app.application.workbench.formal_model_calls import (
                    FormalModelCalls,
                )

                await FormalModelCalls(self.services).scope(
                    selected["owner_actor_id"], session, runtime
                )
            else:
                await check_runtime_method(
                    self.repo,
                    selected["owner_actor_id"],
                    session,
                    runtime,
                    resource_delegations=self.services.resource_delegations,
                )
        except CapabilityError as exc:
            raise Forbidden(exc.message) from exc
        return selected

    @asynccontextmanager
    async def verified_helper(
        self,
        session_id: str,
        token: str,
        name: str,
        arguments: dict[str, Any],
        meta: dict[str, Any] | None,
    ) -> AsyncIterator[tuple[dict[str, Any], FunctionRevision, ToolInvocation]]:
        # Wait for the runner ACK outside locks. Recheck after serializing with
        # turn completion, selection changes and revocation before returning data.
        await self.verify_invocation(session_id, token, name, arguments, meta)
        async with self.repo.transaction():
            selected = await self.runtime(session_id, token)
            owner = selected["owner_actor_id"]
            await self.services.scope.lock_turn(owner, session_id)
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            invocation = await self.verify_invocation(
                session_id, token, name, arguments, meta, observe_seconds=0
            )
            revision = (await registered_helpers(self.repo, [name])).get(name)
            if (
                not revision
                or selected["runtime"].get("helper_digests", {}).get(name)
                != revision.digest
            ):
                raise Forbidden("Session tool registration changed; prepare a new turn")
            if not schema_validator(revision.contract.input_schema).is_valid(arguments):
                raise Forbidden("Invalid session tool arguments")
            yield selected, revision, invocation
            if name != "skill_files":
                return
            await self.repo.append_event(
                session_id=session_id,
                kind="tool",
                event_type="capability/resource_read",
                payload={
                    "registered_source": revision.model_dump(exclude={"contract"}),
                    "invocation": invocation.snapshot(),
                    "arguments_digest": digest(arguments),
                    "resource": {
                        "skill_id": arguments["skill_id"],
                        **selected["runtime"]["packages"][arguments["skill_id"]],
                    },
                    "scope_id": selected["runtime"]["scope_id"],
                },
            )

    async def skill_resource(
        self,
        session_id: str,
        token: str,
        arguments: dict[str, Any],
        *,
        meta: dict[str, Any] | None = None,
        listing: bool = False,
    ) -> dict[str, Any]:
        name = "skill_files" if listing else "skill_read"
        async with self.verified_helper(session_id, token, name, arguments, meta) as (
            selected,
            revision,
            invocation,
        ):
            if listing and set(arguments) - {"skill_id", "offset"}:
                raise Forbidden("Invalid skill_files arguments")
            request = SkillRead.model_validate(
                {**arguments, "path": "SKILL.md"} if listing else arguments
            )
            owner = selected["owner_actor_id"]
            runtime = selected["runtime"]
            spec = runtime.get("packages", {}).get(request.skill_id)
            if not spec or request.skill_id not in runtime.get("skills", []):
                raise Forbidden("Skill is outside the selected scope")
            asset = await self.repo.capability_asset(owner, request.skill_id, lock=True)
            if (
                asset["status"] != "active"
                or asset["revision"] != spec["revision"]
                or asset["detail"]["digest"] != spec["digest"]
            ):
                raise Forbidden("Skill changed or was disabled")
            if listing:
                files = asset["detail"]["files"]
                end = min(request.offset + 50, len(files))
                result = {
                    "skill_id": asset["id"],
                    "version": asset["detail"]["version"],
                    "files": files[request.offset : end],
                    "next_offset": end if end < len(files) else None,
                }
                check_output(revision, result)
                return result
            file = resource_metadata(asset["detail"]["files"], request)
            data = await self.repo.skill_file(owner, asset["id"], file["path"])
            result = resource_result(asset["detail"]["version"], file, data, request)
            if result["path"] == "SKILL.md" and request.offset == 0:
                assets = await self.repo.capability_assets(owner)
                available = self.runtime_tools(runtime)
                dependencies = SkillOperations(
                    self.services.operations, assets
                ).dependencies(
                    asset, available, allowed=skill_use.step_operations(runtime)
                )
                programs = await programs_for(self.repo, owner, [asset])
                result["program_dependencies"] = [
                    {
                        **match,
                        **skill_use.program_link(
                            asset, runtime, available, match, requirement
                        ),
                        "purpose": requirement["purpose"],
                        "trigger": requirement.get("trigger"),
                        "origin": requirement["origin"],
                    }
                    for match, requirement in zip(
                        programs.matches(asset["detail"]),
                        asset["detail"].get("program_requirements", []),
                        strict=True,
                    )
                ]
                result["connection_dependencies"] = [
                    {
                        "service_url": d["service_url"],
                        "tool_name": d["tool_name"],
                        "purpose": d["purpose"],
                        "origin": d["origin"],
                        "status": d["status"],
                        "selected_tools": [
                            c["key"]
                            for c in d["candidates"]
                            if c["key"] in available and c["status"] == "active"
                        ],
                    }
                    for d in dependencies
                ]
            binding = runtime.get("method") or {}
            await self.repo.append_event_once(
                session_id=session_id,
                task_id=binding.get("task_id"),
                attempt_id=binding.get("attempt_id"),
                kind="tool",
                event_type="capability/skill_read",
                same={"invocation": {"key": invocation.key}},
                payload={
                    "invocation": invocation.snapshot(),
                    "registered_source": revision.model_dump(exclude={"contract"}),
                    "method": binding or None,
                    "arguments_digest": digest(arguments),
                    "selection_revision": runtime["selection_revision"],
                    "revision": asset["revision"],
                    "connection_name": asset["name"],
                    "skill_id": asset["id"],
                    "version": asset["detail"]["version"],
                    "digest": asset["detail"]["digest"],
                    "path": result["path"],
                    "sha256": result["sha256"],
                    "scope_id": runtime["scope_id"],
                    "offset": request.offset,
                    **(
                        {
                            "text_end": request.offset + len(result["text"]),
                            "eof": result["next_offset"] is None,
                        }
                        if result.get("text")
                        else {}
                    ),
                },
            )
            check_output(revision, result)
            return result

    async def verify_invocation(
        self,
        session_id: str,
        token: str,
        name: str,
        arguments: dict[str, Any],
        meta: object,
        *,
        observe_seconds: float = 2,
    ) -> ToolInvocation:
        selected = await self.runtime(session_id, token)
        owner = selected["owner_actor_id"]
        session = await self.repo.get_session(session_id, owner_actor_id=owner)
        invocation = await verify_tool_invocation(
            self.repo,
            owner=owner,
            sandbox=str(session["sandbox_id"]),
            server="sunmoon_capabilities",
            name=name,
            arguments=arguments,
            meta=meta,
            session_id=session_id,
            observe_seconds=observe_seconds,
        )
        deadline = asyncio.get_running_loop().time() + observe_seconds
        while True:
            async with observation(self.repo, observe_seconds):
                selected = await self.runtime(session_id, token)
                runtime = selected["runtime"]
                ready = runtime.get("status") == "applied"
                if ready and runtime.get("turn_id") != invocation.turn_id:
                    raise Forbidden(
                        "Capability request belongs to another execution turn"
                    )
                binding = runtime.get("method")
                if ready and runtime.get("formal_probe"):
                    attempt = await self.repo.attempt_for_runtime_turn(
                        session_id=session_id,
                        thread_id=invocation.thread_id,
                        turn_id=invocation.turn_id,
                    )
                    if (
                        attempt
                        and str(attempt["id"]) != runtime["formal_probe"]["attempt_id"]
                    ):
                        raise Forbidden(
                            "Capability request belongs to another model probe"
                        )
                    ready = attempt is not None
                elif ready and binding:
                    attempt = await self.repo.attempt_for_runtime_turn(
                        session_id=session_id,
                        thread_id=invocation.thread_id,
                        turn_id=invocation.turn_id,
                    )
                    if attempt and str(attempt["id"]) != binding["attempt_id"]:
                        raise Forbidden(
                            "Capability request belongs to another method execution"
                        )
                    ready = attempt is not None
                elif ready:
                    session = await self.repo.get_session(
                        session_id, owner_actor_id=owner
                    )
                    if session["wheel"] != Wheel.user or session.get("active_task_id"):
                        raise Forbidden(
                            "Capability request is not from an accepted user turn"
                        )
                    ready = await self.repo.is_accepted_user_turn(
                        session_id=session_id,
                        thread_id=invocation.thread_id,
                        turn_id=invocation.turn_id,
                    )
            if ready:
                break
            # Host turn binding and acceptance are recorded after turn/start returns;
            # an MCP HTTP request may arrive first. No work or row lock while waiting.
            if asyncio.get_running_loop().time() >= deadline:
                raise Forbidden("Capability turn has not been verified by the runner")
            await asyncio.sleep(0.05)
        return invocation
