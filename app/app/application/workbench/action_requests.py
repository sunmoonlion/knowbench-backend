"""Accept one action, present the original decision and record its outcome."""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.application.workbench import (
    dispatch_authority,
    skill_use,
)
from app.application.workbench.call_policy import (
    authorize_operation,
)
from app.application.workbench.calls import call_context
from app.application.workbench.gateway_helpers import (
    managed_result,
)
from app.application.workbench.ledger import Ledger
from app.application.workbench.method_capabilities import (
    check_runtime_method,
)
from app.application.workbench.tool_registry import (
    registered_call,
)
from app.domain.workbench.call_approval import read_offer
from app.domain.workbench.capabilities import (
    ActionDecision,
    CapabilityError,
    digest,
    require_open_protocol,
)
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.skill_execution import (
    public_call,
)
from app.domain.workbench.states import (
    TaskState,
    WaitingReason,
)
from app.domain.workbench.tool_registry import (
    check_session_entry,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class ActionRequests:
    def __init__(self, services: Capabilities) -> None:
        self.services = services
        self.repo = services.repo

    async def request_call(
        self,
        session_id: str,
        token: str,
        key: str,
        arguments: dict[str, Any],
        *,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        selected = await self.services.gateway.runtime(session_id, token)
        runtime = selected["runtime"]
        spec = runtime.get("tools", {}).get(key)
        if spec is None:
            if runtime.get("formal_probe"):
                raise Forbidden(
                    "Only the pinned candidate is available to this model probe"
                )
            raise Forbidden("Tool is outside the selected scope")
        check_session_entry(key, spec, probe=bool(runtime.get("formal_probe")))
        if spec.get("execution_kind") == "conversation_program":
            from app.application.workbench import turn_programs

            return await turn_programs.request(
                self.services, session_id, token, key, arguments, meta
            )
        if spec.get("execution_kind") == "formal_method_model":
            from app.application.workbench.formal_method_calls import FormalMethodCalls

            return await FormalMethodCalls(self.services).request_model(
                session_id, token, key, arguments, meta=meta
            )
        if selected["runtime"].get("formal_probe"):
            from app.application.workbench.formal_model_calls import FormalModelCalls

            return await FormalModelCalls(self.services).request(
                session_id, token, key, arguments, meta=meta
            )
        invocation = await self.services.gateway.verify_invocation(
            session_id, token, key, arguments, meta
        )
        selected = await self.services.gateway.runtime(session_id, token)
        owner = selected["owner_actor_id"]
        spec = selected["runtime"].get("tools", {}).get(key)
        if (
            not spec
            or (
                not selected["runtime"].get("method")
                and spec.get("execution_kind") != "skill_script"
                and key not in selected["detail"].get("tools", [])
                and key != selected["runtime"].get("temporary_operation")
            )
            or selected["runtime"].get("selection_revision") != selected["revision"]
        ):
            raise Forbidden("Tool is outside the selected scope")
        connection = await self.repo.capability_asset(owner, spec["source_asset_id"])
        if (
            connection["status"] != "active"
            or connection["revision"] != spec["revision"]
        ):
            raise CapabilityError("Connection changed or was disabled")
        if len(json.dumps(arguments).encode()) > 64000:
            raise CapabilityError("Arguments exceed the limit")
        if (
            spec.get("execution_kind") == "skill_script"
            and not self.services.script_executor
        ):
            raise CapabilityError("Skill script executor is unavailable")
        observed = arguments
        arguments, skill_id = skill_use.separate(spec, selected["runtime"], observed)
        registered = registered_call(connection, spec)
        decision = authorize_operation(
            registered,
            arguments,
            paired=connection["detail"].get("paired"),
            operations=self.services.operations,
            method=bool(selected["runtime"].get("method")),
            access=spec.get("access"),
            operation_digest=spec.get("operation_digest"),
        )
        operation = decision.operation
        if not decision.requires_approval:
            raise CapabilityError("Unexpected managed operation approval policy")
        intent = {
            "invocation": {
                **invocation.snapshot(),
                "result_recipient": selected["runtime"]["result_recipient"],
            },
            "source_asset_id": connection["id"],
            "connection_id": connection["id"]
            if connection["kind"] == "connection"
            else None,
            "revision": connection["revision"],
            "connection_name": connection["name"],
            "account_label": connection["detail"].get(
                "account_label", "隔离云端容器（无联网与本地文件访问）"
            ),
            "purpose": selected["runtime"].get(
                "purpose", selected["detail"].get("purpose", "")
            ),
            "tool": spec["tool"],
            "arguments": arguments,
            "selection_revision": selected["revision"],
            "runtime": selected["runtime"]["token_hash"],
            "method": selected["runtime"].get("method"),
            **({"operation": operation} if operation is not None else {}),
            **(
                {"access": spec.get("access")}
                if selected["runtime"].get("method") and operation is not None
                else {}
            ),
            **(
                {
                    "execution_kind": "skill_script",
                    "script_executor_digest": self.services.script_executor.target.key,
                }
                if spec.get("execution_kind") == "skill_script"
                and self.services.script_executor
                else {}
            ),
        }
        if not intent["purpose"] and intent.get("access"):
            intent["purpose"] = intent["access"]["requirement"]["data_transfer"][
                "purpose"
            ]
        intent.update(
            await read_offer(self.repo, owner, intent, selected["runtime"], key)
        )
        async with self.repo.transaction():
            await self.services.scope.lock_turn(owner, session_id)
            # Serializes duplicate model requests on this session before opening approval.
            locked = await self.repo.capability_selection(owner, session_id, lock=True)
            if (
                locked["revision"] != selected["revision"]
                or locked["runtime"].get("token_hash") != intent["runtime"]
            ):
                raise CapabilityError("The selected authorization changed")
            # Revalidate the scope after acquiring the serialization lock.
            await self.services.gateway.verify_invocation(
                session_id, token, key, observed, meta, observe_seconds=0
            )
            from app.application.workbench import lookup_views

            if view := lookup_views.proposal(locked["runtime"], intent):
                intent["view_basis"] = view
            if skill_id:
                intent["skill_basis"] = await skill_use.basis(
                    self.repo, owner, locked["runtime"], intent, skill_id, registered
                )
            identity = digest(intent)
            existing = await self.repo.capability_call_by_invocation(
                owner, session_id, invocation.key
            )
            if existing:
                if existing["digest"] != identity:
                    raise Forbidden(
                        "Invocation identity was reused for a different operation"
                    )
                return await managed_result(self.services, locked, existing)
            binding = selected["runtime"].get("method")
            if binding:
                session = await self.repo.get_session(session_id, owner_actor_id=owner)
                await check_runtime_method(
                    self.repo,
                    owner,
                    session,
                    selected["runtime"],
                    lock=True,
                    resource_delegations=self.services.resource_delegations,
                )
                task = await self.repo.get_task(binding["task_id"])
                if task["state"] == TaskState.WAITING:
                    waits = await self.repo.task_waits(binding["task_id"])
                    if not waits or any(
                        row["kind"] != "tool_approval"
                        or not row["request_id"]
                        or row.get("capability_call_id")
                        or row.get("thread_id") != invocation.thread_id
                        or row.get("turn_id") != invocation.turn_id
                        for row in waits
                    ):
                        raise CapabilityError(
                            "Resolve the current method approval before another operation"
                        )
                elif task["state"] != TaskState.RUNNING or task.get(
                    "active_interaction_id"
                ):
                    raise CapabilityError("The step cannot open an action request")
            call_id = str(uuid.uuid4())
            origin = None
            if intent.get("read_offer_key") and (
                not binding or task["state"] != TaskState.WAITING
            ):
                origin = await self.repo.active_call_read_scope(
                    owner,
                    session_id,
                    intent["read_offer_key"],
                    intent["operation"]["resources"],
                )
            if origin:
                iid, approval_token = None, ""
                intent["read_approval_id"] = origin
                source = await self.repo.capability_call(owner, origin)
                intent["read_approval_until"] = source["read_scope_until"].isoformat()
            else:
                from app.application.workbench.business_approval import action_prompt

                iid, approval_token = await self.record_approval(
                    session_id, binding, action_prompt(call_id, intent), identity
                )
            detail = {**intent, "approval_token": approval_token}
            context = await call_context(
                self.repo, owner, invocation, task_id=(binding or {}).get("task_id")
            )
            call = await self.repo.add_call(
                {
                    **context,
                    "kind": "tool",
                    "origin": "managed",
                    "call_key": invocation.key,
                    "registration_id": registered.tool_id,
                    "registration_digest": registered.descriptor_digest,
                    "id": call_id,
                    "owner_actor_id": owner,
                    "session_id": session_id,
                    "source_asset_id": connection["id"],
                    "connection_id": connection["id"]
                    if connection["kind"] == "connection"
                    else None,
                    "interaction_id": iid,
                    "digest": identity,
                    "status": "dispatching" if origin else "awaiting_approval",
                    "detail": detail,
                }
            )
        if origin:
            done = await self.services.delivery.send(owner, call, connection, detail)
            # The user may withdraw the grant while the remote read is in flight.
            # Keep its actual outcome, and release data only to the original scope.
            try:
                return await self.method_call_result(session_id, token, call_id)
            except Forbidden:
                return {
                    "call_id": call_id,
                    "status": "authorization_changed"
                    if done["status"] == "succeeded"
                    else done["status"],
                    "result": None,
                }
        return {
            "call_id": call_id,
            "status": "awaiting_approval",
            "message": "No external operation has run. Await the user's decision in the capability panel; do not report success. Read action_result after approval.",
        }

    async def record_approval(
        self,
        session_id: str,
        binding: dict[str, Any] | None,
        prompt: InteractionPrompt,
        identity: str,
    ) -> tuple[str, str]:
        approval_token = secrets.token_urlsafe(32)
        if binding:
            opened = await Ledger(self.repo).open_interaction(
                binding["task_id"],
                attempt_id=binding["attempt_id"],
                kind="tool_approval",
                prompt=prompt,
                subject_digest=identity,
                waiting_reason=WaitingReason.APPROVAL,
                ttl=timedelta(minutes=15),
            )
            iid, approval_token = opened["interaction_id"], opened["token"]
        else:
            iid = await self.repo.insert_interaction(
                session_id=session_id,
                task_id=None,
                attempt_id=None,
                kind="tool_approval",
                prompt=prompt.model_dump(),
                subject_digest=identity,
                token=approval_token,
                target_state_version=None,
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            )
        if not binding:
            await self.repo.append_event(
                session_id=session_id,
                kind="approval",
                event_type="interaction/opened",
                payload={
                    "interaction_id": iid,
                    "kind": "tool_approval",
                    "token": approval_token,
                    "subject_digest": identity,
                    "subject": prompt.subject,
                    "prompt": prompt.model_dump(),
                },
            )
        return iid, approval_token

    async def calls(
        self, owner: str, session_id: str, call_id: str | None = None
    ) -> list[dict[str, Any]]:
        from app.application.workbench.business_approval import calls_for_review

        session = await self.repo.get_session(session_id, owner_actor_id=owner)
        calls = await self.repo.capability_calls(owner, session_id, call_id)
        return await calls_for_review(self.services, owner, session, calls)

    async def method_call_result(
        self, session_id: str, token: str, call_id: str
    ) -> dict[str, Any]:
        """Short polling transaction; no connection is held while the HTTP stream sleeps."""
        selected = await self.services.gateway.runtime(session_id, token)
        call = await self.repo.capability_call(selected["owner_actor_id"], call_id)
        if call["detail"].get("program_turn"):
            from app.application.workbench import turn_programs

            async with self.repo.transaction():
                return await turn_programs.result(self.services, selected, call)
        if call["detail"].get("execution_kind") == "formal_method_model":
            from app.application.workbench.formal_method_calls import FormalMethodCalls

            return await FormalMethodCalls(self.services).model_result(
                session_id, token, call_id
            )
        async with self.repo.transaction():
            await self.services.scope.lock_call(selected["owner_actor_id"], call)
            selected = await self.services.gateway.runtime(session_id, token)
            owner = selected["owner_actor_id"]
            call = await self.repo.capability_call(owner, call_id)
            if selected["runtime"].get("formal_probe"):
                from app.domain.workbench.formal_model import (
                    is_probe_call,
                    probe_context,
                    probe_reply,
                )

                bound = selected["runtime"]["formal_probe"]
                if (
                    call["session_id"] != session_id
                    or not is_probe_call(call["detail"])
                    or probe_context(call["detail"]).get("attempt_id")
                    != bound["attempt_id"]
                    or call["detail"].get("runtime")
                    != selected["runtime"]["token_hash"]
                ):
                    raise Forbidden("Operation belongs to another model probe")
                return probe_reply(call)
            if (
                call["session_id"] != session_id
                or call["detail"].get("method") != selected["runtime"].get("method")
                or call["detail"]["runtime"] != selected["runtime"]["token_hash"]
            ):
                raise Forbidden("Operation belongs to another method execution")
            return await managed_result(self.services, selected, call)

    async def decide(
        self, owner: str, call_id: str, body: ActionDecision
    ) -> dict[str, Any]:
        # The caller supplies only the common approval decision. Dispatch identity
        # comes from the persisted call, never a browser-selected execution mode.
        peek = await self.repo.capability_call(owner, call_id)
        if body.decision == "accept" and peek["status"] == "awaiting_approval":
            require_open_protocol(
                peek["detail"].get("execution_kind", ""),
                peek["detail"].get("tool", {}).get("name", ""),
            )
        if peek["detail"].get("program_turn"):
            from app.application.workbench import turn_programs

            return await turn_programs.decide(self.services, owner, peek, body)
        if peek["detail"].get("execution_kind") == "formal_method_model":
            from app.application.workbench.formal_method_calls import FormalMethodCalls

            return (
                await FormalMethodCalls(self.services).decide(owner, call_id, body)
            )["call"]
        if peek["detail"].get("execution_kind") in (
            "formal_function",
            "formal_mcp",
            "formal_a2a",
            "formal_script",
            "formal_instruction",
            "formal_probe",
        ):
            return await self.services.host_calls.decide(owner, peek, body)
        async with self.repo.transaction():
            await self.services.scope.lock_call(owner, peek)
            call = await self.repo.capability_call(owner, call_id, lock=True)
            from app.application.workbench.business_approval import business_response

            response = await business_response(self.repo, owner, call, body)
            if response is None:
                return public_call(call)
            selected = await self.repo.capability_selection(
                owner, call["session_id"], lock=True
            )
            connection = await self.repo.capability_asset(
                owner, call["source_asset_id"], lock=True
            )
            intent = call["detail"]
            if body.decision == "accept":
                await dispatch_authority.check_managed_action(
                    self.services, owner, call, connection, selected, intent
                )
                if body.remember_read:
                    expiry = datetime.fromisoformat(intent["read_offer_until"])
                    if expiry <= datetime.now(UTC):
                        raise CapabilityError("The read scope has expired")
                    await self.repo.grant_call_read_scope(
                        owner, call_id, intent["read_offer_key"], expiry
                    )
            answered = await Ledger(self.repo).respond_interaction(
                call["interaction_id"],
                token=body.token,
                response=response,
                target_state_version=body.target_state_version,
                owner_actor_id=owner,
                subject_digest=body.subject_digest,
            )
            if intent.get("method") and answered.get("state") != TaskState.WAITING:
                await Ledger(self.repo).transition(
                    intent["method"]["task_id"],
                    TaskState.RUNNING,
                    reason={"resume_active_attempt": intent["method"]["attempt_id"]},
                )
            status = "pending_dispatch" if body.decision == "accept" else "declined"
            await self.repo.update_call(owner, call_id, status, intent)
        if status == "pending_dispatch":
            return await self.services.delivery.dispatch_approved(owner, call_id)
        return public_call(await self.repo.capability_call(owner, call_id))
