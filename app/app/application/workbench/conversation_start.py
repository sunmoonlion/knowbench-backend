"""Prepare one accepted user turn and bind its delivery basis before I/O."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.application.ports.workbench import (
    AppServerConnection,
)
from app.application.workbench import (
    operation_needs,
    turn_recovery,
)
from app.application.workbench.default_agent import DefaultAgent
from app.application.workbench.engine.policy import TurnAccess
from app.application.workbench.execution_evidence import tool_snapshot
from app.application.workbench.runtime_tools import (
    mounted_session_tools,
)
from app.application.workbench.session_service import SessionService
from app.application.workbench.turn_models import (
    require_turn_route,
)
from app.domain.workbench.engine_observation import EngineUse
from app.domain.workbench.engine_release import CODEX_VERSION
from app.domain.workbench.errors import (
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.message_resources import check_binding
from app.domain.workbench.projects import (
    ExecutionScene,
)
from app.domain.workbench.resource_context import SEARCH, Prompt, wire_bytes

if TYPE_CHECKING:
    from app.application.workbench.runner import Runner, SandboxLink


@dataclass(frozen=True)
class PreparedStart:
    agent: DefaultAgent
    link: SandboxLink
    client: AppServerConnection
    thread_id: str
    inputs: list[dict[str, Any]]
    access: TurnAccess
    scope: str | None
    tools: list[str] | None
    mounted: list[str] | None


async def prepare_start(
    runner: Runner,
    agent: DefaultAgent,
    link: SandboxLink,
    client: AppServerConnection,
    session: dict[str, Any],
    cmd: dict[str, Any],
) -> PreparedStart | None:
    payload, session_id = cmd["payload"], cmd["session_id"]
    continuation = payload.get("operation_need")
    binding = payload.get("resources")
    if bool(continuation) == bool(binding):
        raise StaleStateVersion("Missing or conflicting turn resource scope")
    restricted = bool(continuation or (binding and binding["mode"] != "session"))
    if continuation:
        try:
            await link.ensure_thread(session["thread_id"])
        except (OSError, RuntimeError, ValueError, WorkbenchError) as exc:
            raise operation_needs.ContinuationWithheld("sandbox") from exc
    else:
        session = await runner._ensure_session_thread(link, client, session, cmd)
    if session["wheel"] != payload["by"]:
        raise RuntimeError(
            f"wheel is held by {session['wheel']}; turn by {payload['by']} refused"
        )
    plan = await runner.turn_plan(session=session, scene=ExecutionScene.CONVERSATION)
    plan = await plan.assigned(agent.assignment, runner.stores, session)
    await link.announce(session["thread_id"], plan)
    route = agent.assignment.planned_model
    if route is None:
        raise StaleStateVersion("No model for the active role")
    capability_inputs = await link.prepare_capabilities(
        session["thread_id"],
        scene=ExecutionScene.CONVERSATION,
        result_recipient=agent.assignment.result_recipient(),
        prompt=Prompt(
            route.provider,
            route.model,
            wire_bytes(
                [payload["text"], plan.duty, plan.facts, plan.access.parameters()]
            ),
        ),
        **({"continuation": continuation} if continuation else {"binding": binding}),
    )
    prepared_scope = link.capability_scopes.get(session["thread_id"])
    execution_tools = (
        tool_snapshot(link.capability_config.get(session["thread_id"]))
        if prepared_scope
        else None
    )
    if SEARCH in (execution_tools or ()):
        restricted = True
    await link.configure_search_scope(session["thread_id"], restricted=restricted)
    mounted = await mounted_session_tools(client, session["thread_id"], execution_tools)
    link.models[session["thread_id"]] = route.model
    async with runner.stores() as repo, repo.transaction():
        current = await repo.get_session(session_id, for_update=True)
        if (
            current["wheel"] != "user"
            or current["thread_id"] != session["thread_id"]
            or current["state_version"] != session["state_version"]
        ):
            raise StaleStateVersion("Session changed before dispatch")
        if binding:
            selected = await repo.capability_selection(
                str(current["owner_actor_id"]), session_id, lock=True
            )
            check_binding(binding, selected)
            if prepared_scope and selected["runtime"].get("scope_id") != prepared_scope:
                raise StaleStateVersion("Turn resource scope was replaced")
        await repo.require_dispatch(cmd, scope=prepared_scope)
        row = await repo.accepted_request(
            str(current["owner_actor_id"]), payload["request_id"]
        )
        if (
            not row
            or str(row["session_id"]) != str(session_id)
            or str(row["command_id"]) != cmd["id"]
            or row["session_revision"] != current["state_version"]
            or row["ack_count"]
        ):
            raise StaleStateVersion("Start already acknowledged or replaced")
        if row["operation_id"]:
            await SessionService(repo).bind_user_interrupt(current, row)
            await repo.withdraw_prepared_start(cmd)
            await repo.append_event(
                session_id=session_id,
                kind="turn",
                event_type="turn/cancelled",
                payload={
                    "request_id": row["request_id"],
                    "operation_id": str(row["operation_id"]),
                },
            )
            return
        await require_turn_route(repo, current, agent.assignment, linked=link.sandbox)
        if continuation:
            if not runner.capabilities:
                raise operation_needs.ContinuationWithheld("runtime")
            await operation_needs.require_prepared(
                runner.capabilities(repo), current, payload, prepared_scope
            )
        if (
            not client.handshake
            or not client.handshake.accepted
            or link.client is not client
        ):
            raise StaleStateVersion("The original connection changed")
        access = plan.access.without_device() if restricted else plan.access
        await repo.bind_turn_engine(
            cmd,
            session["thread_id"],
            EngineUse(client.handshake, access.environment_key is not None),
        )
        # A plain reply can still be verified if the only optional tool
        # could propose a need. Native history rejects any actual tool item.
        if (
            (not prepared_scope or execution_tools in ([], [operation_needs.HELPER]))
            and not continuation
            and not capability_inputs
            and session["kind"] in ("chat", "work")
            and link.sandbox.get("codex_version") == CODEX_VERSION
        ):
            await repo.bind_native_turn(
                cmd,
                turn_recovery.native_binding(
                    current,
                    link.sandbox,
                    payload,
                    agent.assignment.record(),
                    scope=prepared_scope or None,
                    tools=execution_tools,
                ),
            )
    return PreparedStart(
        agent=agent,
        link=link,
        client=client,
        thread_id=session["thread_id"],
        inputs=capability_inputs,
        access=access,
        scope=prepared_scope,
        tools=execution_tools,
        mounted=mounted,
    )
