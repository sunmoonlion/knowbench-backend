"""Candidate-only MCP scope for one authenticated model incubation turn."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.application.workbench.formal_host_calls import FormalHostCalls
from app.application.workbench.gateway_helpers import gateway_scope
from app.application.workbench.tool_invocation import verify_tool_invocation
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.formal_execution import (
    FormalTaskSnapshot,
    probe_procedure,
    snapshot_for_task,
)
from app.domain.workbench.formal_model import (
    PROBE_SERVER,
    PROBE_TOOL,
    probe_event,
    probe_reply,
    validate_model_call,
)
from app.domain.workbench.formal_slot_schema import slot_object_schema
from app.domain.workbench.program_extraction import extraction_schema
from app.domain.workbench.states import ATTEMPT_TERMINAL, TaskState

if TYPE_CHECKING:
    from app.application.workbench.formal_host_calls import HostContext


def bind_model_intent(context: HostContext, model: dict[str, Any]) -> None:
    intent = context.intent
    if intent["execution_kind"] == "formal_script":
        intent["extraction_event"] = model["extraction_event"]
    else:
        intent.update(
            execution_kind="formal_probe", formal_probe=intent.pop("formal_host")
        )
    intent.update(
        invocation=model["invocation"].snapshot(),
        runtime=model["selected"]["runtime"]["token_hash"],
        selection_revision=model["selected"]["revision"],
    )


class FormalModelCalls:
    def __init__(self, capabilities):
        self.capabilities, self.repo = capabilities, capabilities.repo

    async def scope(
        self,
        owner: str,
        session: dict[str, Any],
        runtime: dict[str, Any],
        *,
        lock: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any], FormalTaskSnapshot]:
        bound = runtime.get("formal_probe") or {}
        if (
            not bound
            or session["wheel"] != "runtime"
            or str(session.get("active_task_id")) != bound.get("task_id")
        ):
            raise CapabilityError("Model probe no longer owns this session")
        task = await self.repo.get_task(
            bound["task_id"], owner_actor_id=owner, for_update=lock
        )
        attempt = await self.repo.get_attempt(bound["attempt_id"], for_update=lock)
        snapshot = snapshot_for_task(task)
        if (
            not snapshot.uses_probe
            or task["pack_digest"] != bound.get("snapshot_digest")
            or str(task["session_id"]) != str(session["id"])
            or str(task.get("active_attempt_id")) != bound["attempt_id"]
            or str(attempt["task_id"]) != str(task["id"])
            or task["state"] not in (TaskState.RUNNING, TaskState.WAITING)
            or task.get("cancel_requested_at")
            or attempt["status"] in ATTEMPT_TERMINAL
            or (attempt.get("refs") or {}).get("snapshot_digest") != task["pack_digest"]
            or not (attempt.get("refs") or {}).get("formal_model_probe")
        ):
            raise CapabilityError("Model probe identity or active attempt changed")
        if task["state"] == TaskState.WAITING:
            if not task.get("active_interaction_id"):
                raise CapabilityError("Probe is waiting outside its direct operation")
            interaction = await self.repo.get_interaction(
                str(task["active_interaction_id"])
            )
            if str(interaction.get("attempt_id")) != bound["attempt_id"] or not (
                (interaction.get("prompt") or {}).get("subject") or {}
            ).get("capability_call_id"):
                raise CapabilityError("Probe is waiting outside its direct operation")
        return task, attempt, snapshot

    async def prepare(self, owner: str, session_id: str) -> dict[str, Any]:
        if not self.capabilities.runtime_url:
            raise CapabilityError("Candidate MCP gateway is unavailable")
        async with self.repo.transaction():
            session = await self.repo.get_session(session_id, owner_actor_id=owner)
            task = await self.repo.get_task(
                str(session["active_task_id"]), owner_actor_id=owner, for_update=True
            )
            attempt_id = str(task.get("active_attempt_id"))
            snapshot = snapshot_for_task(task)
            bound = {
                "task_id": str(task["id"]),
                "attempt_id": attempt_id,
                "snapshot_digest": task["pack_digest"],
            }
            _, attempt, _ = await self.scope(
                owner, session, {"formal_probe": bound}, lock=True
            )
            if (attempt.get("refs") or {}).get("runtime_turn_id"):
                raise CapabilityError("This model probe already started its only turn")
            target = await FormalHostCalls(self.capabilities).probe_target(
                owner, str(task["id"]), attempt_id
            )
            procedure = probe_procedure(snapshot)
            tool = {
                "name": PROBE_TOOL,
                "description": "提交获准字段及原文行号，经批准后运行指定版本。"
                if snapshot.program_excerpt
                else "Call this exact candidate method once using the supplied test inputs. User approval is required. Its result, not model prose, is the method output.",
                "inputSchema": extraction_schema(procedure)
                if snapshot.program_excerpt
                else slot_object_schema(procedure.inputs),
            }
            selected = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            token = secrets.token_urlsafe(32)
            runtime = {
                **gateway_scope(token),
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "selection_revision": selected["revision"],
                "status": "prepared",
                "formal_probe": bound,
                "tools": {
                    PROBE_TOOL: {
                        "execution_kind": "formal_probe",
                        "tool": tool,
                        "implementation_tool": target.registration.descriptor(),
                        "service_url": target.registration.service,
                        "operation_digest": target.access["operation_digest"],
                        "access": target.access,
                        "source_asset_id": str(snapshot.draft.source.asset_id)
                        if snapshot.draft.source and snapshot.draft.source.asset_id
                        else None,
                        **(
                            {"registered_source": target.registered_source}
                            if target.registered_source
                            else {}
                        ),
                        "revision": target.asset["revision"],
                    }
                },
                "packages": {},
                "skills": [],
                "method": None,
            }
            await self.repo.capability_runtime(owner, session_id, runtime)
        return {
            "scope_id": runtime["scope_id"],
            "revision": selected["revision"],
            "inputs": [],
            "config": {
                "mcp_servers.sunmoon_capabilities": {
                    "enabled": True,
                    "url": self.capabilities.runtime_url.rstrip("/") + "/" + session_id,
                    "http_headers": {"Authorization": "Bearer " + token},
                    "enabled_tools": [PROBE_TOOL],
                    "required": True,
                    "startup_timeout_sec": 15,
                    "tool_timeout_sec": 960,
                }
            },
        }

    async def request(
        self,
        session_id: str,
        token: str,
        key: str,
        arguments: dict[str, Any],
        *,
        meta: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if key != PROBE_TOOL:
            raise Forbidden(
                "Only the pinned candidate is available to this model probe"
            )
        invocation = await self.capabilities.verify_invocation(
            session_id, token, key, arguments, meta
        )
        selected = await self.capabilities.runtime(session_id, token)
        owner = selected["owner_actor_id"]
        async with self.repo.transaction():
            session = await self.repo.get_session(session_id, owner_actor_id=owner)
            task, attempt, snapshot = await self.scope(
                owner, session, selected["runtime"], lock=True
            )
            await self.capabilities.verify_invocation(
                session_id, token, key, arguments, meta, observe_seconds=0
            )
            if not snapshot.program_excerpt and digest(arguments) != digest(
                snapshot.arguments
            ):
                raise Forbidden("Model probe arguments differ from its case input")
            probe = (attempt.get("refs") or {}).get("formal_model_probe") or {}
            if probe.get("invocation_key") not in (None, invocation.key):
                raise Forbidden("This model probe permits only one method invocation")
            call = await FormalHostCalls(self.capabilities).request(
                owner,
                str(task["id"]),
                str(attempt["id"]),
                model={
                    "invocation": invocation,
                    "selected": selected,
                    "extraction_event": arguments if snapshot.program_excerpt else None,
                },
            )
        return probe_reply(call)

    async def existing_model(self, owner: str, call: dict[str, Any]) -> dict[str, Any]:
        selected = await self.repo.capability_selection(owner, call["session_id"])
        runtime = selected["runtime"]
        session = await self.repo.get_session(call["session_id"], owner_actor_id=owner)
        task, attempt, _ = await self.scope(owner, session, runtime, lock=True)
        validate_model_call(task, attempt, call)
        if (
            runtime.get("status") != "applied"
            or runtime.get("aborted")
            or runtime.get("token_hash") != call["detail"].get("runtime")
            or selected["revision"] != call["detail"].get("selection_revision")
            or runtime.get("selection_revision") != selected["revision"]
            or datetime.fromisoformat(
                runtime.get("expires_at", "1970-01-01T00:00:00+00:00")
            )
            <= datetime.now(UTC)
        ):
            raise CapabilityError("The model probe scope changed before approval")
        raw = call["detail"]["invocation"]
        invocation = await verify_tool_invocation(
            self.repo,
            owner=owner,
            sandbox=str(session["sandbox_id"]),
            server=PROBE_SERVER,
            name=PROBE_TOOL,
            arguments=probe_event(call["detail"]),
            meta={
                "threadId": raw["thread_id"],
                "callId": raw["call_id"],
                "x-codex-turn-metadata": {
                    "thread_id": raw["thread_id"],
                    "turn_id": raw["turn_id"],
                },
            },
            session_id=call["session_id"],
            observe_seconds=0,
        )
        if runtime.get("turn_id") != invocation.turn_id:
            raise CapabilityError("The model probe turn changed before approval")
        return {
            "invocation": invocation,
            "selected": selected,
            "extraction_event": call["detail"].get("extraction_event"),
        }
