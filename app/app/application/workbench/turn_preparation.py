"""Authorize and prepare an exact resource set before opening a turn."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.application.workbench import (
    runtime_preparation,
)
from app.application.workbench.gateway_helpers import (
    gateway_scope,
)
from app.application.workbench.method_capabilities import (
    check_runtime_method,
    method_scope,
)
from app.application.workbench.method_withdrawal import withdraw_path
from app.application.workbench.resource_permissions import (
    active_bindings,
    resource_request_id,
)
from app.application.workbench.resource_waits import hold_permission
from app.domain.workbench.capabilities import (
    CapabilityError,
    disabled_mcp_config,
)
from app.domain.workbench.message_resources import narrow
from app.domain.workbench.projects import ExecutionScene
from app.domain.workbench.resource_context import Prompt
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class TurnPreparation:
    def __init__(self, services: Capabilities) -> None:
        self.services = services
        self.repo = services.repo

    async def refresh_method_authority(self, expected: tuple[str, str]) -> None:
        """Persist a resource withdrawal before the runner's ordinary stop guard.

        This transaction must not be nested in a failing MCP request: raising
        after a revoke would otherwise roll it back. Configuration is the local
        operator snapshot; an explicit owner revoke remains database-wide.
        """
        from app.application.workbench.method_authorizations import (
            check_method_permissions,
        )

        async with self.repo.transaction():
            task = await self.repo.get_task(expected[0], for_update=True)
            if str(task.get("active_attempt_id")) != expected[1]:
                return
            owner, session_id = str(task["owner_actor_id"]), str(task["session_id"])
            session = await self.repo.get_session(
                session_id, owner_actor_id=owner, for_update=True
            )
            if str(session.get("active_task_id")) != expected[0]:
                return
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            runtime = selected["runtime"]
            binding = runtime.get("method") or {}
            if binding.get("attempt_id") != expected[1]:
                return
            attempt = await self.repo.get_attempt(expected[1], for_update=True)
            if attempt["status"] in ATTEMPT_TERMINAL or (attempt.get("refs") or {}).get(
                "permission_revocation"
            ):
                return
            scope = await method_scope(self.repo, owner, session, lock=True)
            if scope is None or scope["context"] != binding.get("context"):
                return
            try:
                await check_method_permissions(
                    self.repo,
                    owner,
                    scope,
                    runtime,
                    resource_delegations=self.services.resource_delegations,
                )
            except CapabilityError:
                rows = await self.repo.resource_decisions(owner, expected[0])
                await withdraw_path(
                    self.repo,
                    owner,
                    session_id,
                    scope,
                    selected,
                    active_bindings(rows),
                    reason="method_permission_unavailable",
                )

    async def hold_method(self, owner: str, session_id: str) -> bool:
        """Pause before opening an attempt or reserving model budget for missing bindings."""
        async with self.repo.transaction():
            session = await self.services.scope.lock_turn(owner, session_id)
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            scope = await method_scope(self.repo, owner, session, lock=True)
            if not scope:
                raise CapabilityError("Method task is no longer active")
            view = await self.services.choices.view(owner, session_id, selected)
            if not view["issues"]:
                return False
            tid = str(scope["task"]["id"])
            entries = active_bindings(await self.repo.resource_decisions(owner, tid))
            context = scope["context"]
            await hold_permission(
                self.repo,
                tid,
                context,
                view["method"]["step_id"],
                request_id=resource_request_id(scope["task"], scope),
                refused=entries.get(context, {}).get("action") == "refuse",
            )
            return True

    async def prepare(
        self,
        owner: str,
        session_id: str,
        *,
        scene: ExecutionScene = ExecutionScene.CONVERSATION,
        previous_gateway: str | None = None,
        result_recipient: str | None = None,
        continuation: str | None = None,
        prompt: Prompt | None = None,
        binding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        scene = ExecutionScene(scene)
        if (binding is not None or continuation) and (
            scene != ExecutionScene.CONVERSATION
            or (binding is not None and continuation)
        ):
            raise CapabilityError("A user selection cannot alter a managed step")
        if scene == ExecutionScene.METHOD:
            from app.application.workbench.formal_model_calls import FormalModelCalls
            from app.domain.workbench.formal_execution import is_formal_model

            session = await self.repo.get_session(session_id, owner_actor_id=owner)
            if session.get("active_task_id") and is_formal_model(
                await self.repo.get_task(
                    str(session["active_task_id"]), owner_actor_id=owner
                )
            ):
                return await FormalModelCalls(self.services).prepare(owner, session_id)
        if binding is not None:
            snapshot = narrow(
                binding, await self.repo.capability_selection(owner, session_id)
            )
            current = {
                "revision": snapshot["revision"],
                "method": None,
                "issues": [],
                "formal_methods": snapshot["detail"].get("formal_methods", []),
            }
        else:
            current = await self.services.choices.selection(owner, session_id)
        if scene == ExecutionScene.CONVERSATION and current["method"]:
            raise CapabilityError("Active method tasks require method execution scope")
        # A task without managed requirements cannot inherit chat authority.
        if scene == ExecutionScene.METHOD and not current["method"]:
            async with self.repo.transaction():
                await self.services.scope.lock_turn(owner, session_id)
                await self.repo.capability_selection(owner, session_id, lock=True)
                await self.repo.capability_runtime(
                    owner, session_id, {"status": "method_managed"}
                )
            return {
                "config": disabled_mcp_config(),
                "inputs": [],
                "revision": None,
            }
        if current["issues"] and scene == ExecutionScene.METHOD:
            raise CapabilityError(
                "Selected capabilities need attention before this turn",
                issues=current["issues"],
            )
        eligible = await self.services.choices.eligible_formal_refs(
            owner, current.get("formal_methods") or []
        )
        async with self.repo.transaction():
            if scene == ExecutionScene.CONVERSATION:
                session = await self.services.scope.conversation(owner, session_id)
            else:
                session = await self.services.scope.lock_turn(owner, session_id)
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            if selected["revision"] != current["revision"]:
                raise CapabilityError("Selection changed during preparation")
            effective = narrow(binding, selected) if binding is not None else selected
            temporary_operation = None
            if continuation:
                from app.application.workbench.operation_needs import (
                    continuation_selection,
                )

                effective, temporary_operation = await continuation_selection(
                    self.services, owner, session_id, selected, continuation
                )
            if binding and binding["mode"] == "none":
                assets = []
                fresh: dict[str, Any] = dict(
                    tools=[],
                    skills=[],
                    formal_methods=[],
                    programs=[],
                    issues=[],
                    skill_mode="explicit",
                    purpose="",
                )
            else:
                assets = await self.repo.capability_assets(owner, lock=True)
                # Recheck under row locks after concurrent disable/refresh.
                fresh = await self.services.choices.view(
                    owner, session_id, effective, eligible=eligible
                )
            if fresh["issues"] and scene == ExecutionScene.METHOD:
                raise CapabilityError(
                    "Capability changed during preparation", issues=fresh["issues"]
                )
            if continuation and (fresh["issues"] or len(fresh["tools"]) != 1):
                from app.application.workbench.operation_needs import (
                    ContinuationWithheld,
                )

                raise ContinuationWithheld("not_loaded")
            inputs: list[dict[str, Any]] = []
            formal_methods = runtime_preparation.available_methods(fresh, scene, inputs)
            (
                session,
                method_binding,
                authorized,
            ) = await runtime_preparation.method_authority(
                self.services, owner, session, session_id, scene, fresh
            )
            tools, packages = runtime_preparation.asset_tools(
                self.services,
                assets,
                fresh,
                authorized,
                method_binding,
                binding=binding,
            )
            programs = []
            if scene == ExecutionScene.CONVERSATION and not continuation:
                programs = await runtime_preparation.include_registered(
                    self.services,
                    owner,
                    formal_methods,
                    eligible,
                    fresh["programs"],
                    tools,
                    inputs,
                )
            from app.application.workbench import turn_inventory

            helpers = await runtime_preparation.helpers_for(
                self.services,
                owner,
                session,
                session_id,
                scene,
                continuation,
                tools,
                packages,
                allow_request=not binding or binding["mode"] != "none",
            )
            admitted = await turn_inventory.activate(
                self.services,
                owner,
                session,
                fresh,
                assets,
                tools,
                packages,
                programs,
                helpers,
                inputs,
                method=method_binding,
                binding=binding,
                prompt=prompt,
            )
            tools, packages, programs = (
                admitted.tools,
                admitted.packages,
                admitted.programs,
            )
            helper_names = list(admitted.helpers)
            helper_digests = {
                name: revision.digest for name, revision in admitted.helpers.items()
            }
            inventory, token = runtime_preparation.gateway(
                self.services.runtime_url,
                method_binding,
                helper_digests,
                tools,
                packages,
                selected,
                previous_gateway,
                admitted.discovery,
            )
            runtime = {
                **gateway_scope(token, result_recipient),
                "inventory": inventory,
                "message": binding,
                "temporary_operation": temporary_operation,
                "load": admitted.report,
                "discovery": admitted.discovery,
                "helper_digests": helper_digests,
                "expires_at": (datetime.now(UTC) + timedelta(hours=24)).isoformat(),
                "selection_revision": selected["revision"],
                "tools": tools,
                "skills": list(packages),
                "skill_mode": fresh["skill_mode"],
                "packages": packages,
                "status": "prepared",
                "method": method_binding,
                "purpose": fresh["purpose"],
            }
            if scene == ExecutionScene.CONVERSATION and not continuation:
                # Freeze this conversation's picks for just this preparation. A
                # late acknowledgement must not consume a later edit.
                runtime["programs"] = programs
            if method_binding:
                await check_runtime_method(
                    self.repo,
                    owner,
                    session,
                    runtime,
                    resource_delegations=self.services.resource_delegations,
                )
                inputs.append(
                    {
                        "type": "text",
                        "text": "This method step may use only the listed managed capabilities. "
                        "External tool calls wait for user approval and return the actual operation result. "
                        "A refusal, expired approval or unknown outcome is not a successful operation. "
                        "Do not retry an unknown external write automatically. "
                        "Confirmed permission ceilings by tool (guidance only; the host enforces these independently): "
                        + json.dumps(
                            {
                                key: spec["access"]["requirement"]
                                for key, spec in tools.items()
                                if spec.get("access")
                            },
                            ensure_ascii=False,
                        ),
                    }
                )
            await self.repo.capability_runtime(owner, session_id, runtime)
        config = runtime_preparation.gateway_config(
            self.services.runtime_url,
            session_id,
            token,
            helper_names,
            tools,
            packages,
            method_binding,
        )
        return {
            "config": config,
            "inputs": inputs,
            "revision": selected["revision"],
            "scope_id": runtime["scope_id"],
        }
