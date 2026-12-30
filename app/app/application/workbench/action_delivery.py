"""Claim, deliver, interrupt and reconcile an approved action."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.application.workbench import (
    dispatch_adapters,
    dispatch_authority,
    script_stops,
    skill_script_dispatch,
    skill_script_receipts,
)
from app.application.workbench.upstream_dispatch import ClaimChanged, UpstreamBusy
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
    call_trace,
    digest,
    external_account,
    require_open_protocol,
)
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.incubation_tools import DispatchGrants
from app.domain.workbench.skill_execution import (
    public_call,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class ActionDelivery:
    def __init__(self, services: Capabilities) -> None:
        self.services = services
        self.repo = services.repo

    async def dispatch_approved(self, owner: str, call_id: str) -> dict[str, Any]:
        from app.application.workbench.approved_dispatch import dispatch

        return await dispatch(self.services, owner, call_id)

    async def initial_send(
        self, owner: str, call: dict[str, Any], intent: dict[str, Any]
    ) -> None:
        from app.application.workbench.approved_dispatch import (
            DeferredBeforeSend,
            DispatchHeld,
            envelope,
        )

        try:
            await self.check_before_send(owner, call, intent)
        except DispatchHeld as exc:
            if call.get("interaction_id") or envelope(call):
                raise DeferredBeforeSend() from exc
            raise

    async def check_before_send(
        self,
        owner: str,
        call: dict[str, Any],
        intent: dict[str, Any],
        *,
        grants: DispatchGrants | None = None,
        collecting: bool = False,
    ) -> None:
        if grants is None:
            grants = await dispatch_authority.grants(self.services, owner, intent)
        async with self.repo.transaction():
            await self.services.scope.lock_call(owner, call)
            current = await self.repo.capability_call(owner, call["id"], lock=True)
            if current["detail"].get("execution_kind") == "registry_script":
                from app.application.workbench.source_tasks import check_script_call

                await check_script_call(
                    self.services, owner, current, collecting=collecting
                )
                return
            if current["status"] != "dispatching":
                raise CapabilityError("The dispatch receipt changed")
            from app.application.workbench.approved_dispatch import check_control

            await check_control(
                self.repo, owner, current, revision=call.get("dispatch_revision")
            )
            await dispatch_authority.verified_adapter(
                self.services,
                owner,
                current,
                intent,
                grants=grants,
                collecting=collecting,
            )

    async def send(
        self,
        owner: str,
        call: dict[str, Any],
        connection: dict[str, Any],
        intent: dict[str, Any],
        knowbase_read: dict[str, Any] | None = None,
        *,
        script_input: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One adapter path; callers must have committed exact approved dispatch."""
        require_open_protocol(
            intent.get("execution_kind", ""), intent.get("tool", {}).get("name", "")
        )
        if external_account(connection):
            require_open_protocol("a2a")
        call_id = call["id"]
        original_intent = digest(intent)
        # Receipt is committed before outbound I/O. No automatic retry after a crash.
        from app.application.workbench.approved_dispatch import (
            DeferredBeforeSend,
            defer_unsent,
        )

        try:
            checked = False

            async def before_send() -> None:
                nonlocal checked
                if checked:
                    raise CapabilityOutcomeUnknown(
                        "This adapter already attempted dispatch"
                    )
                checked = True
                await self.initial_send(owner, call, intent)

            if intent.get("execution_kind") == "formal_script":
                from app.application.workbench.formal_script_execution import dispatch

                await dispatch(self.services, owner, call, intent, connection)
                return public_call(await self.repo.capability_call(owner, call_id))
            if intent.get("execution_kind") == "skill_script":
                if script_input is None:
                    raise CapabilityError("Script execution is unavailable")
                await skill_script_dispatch.start(
                    self.services, owner, call, intent, script_input
                )
                # The runner reconciles the asynchronous Job into this same call.
                return public_call(await self.repo.capability_call(owner, call_id))
            result = await dispatch_adapters.invoke(
                self.services,
                owner,
                call,
                connection,
                intent,
                knowbase_read,
                before_send,
            )
            status = "failed" if result.get("isError") else "succeeded"
            intent["result"] = result
        except ClaimChanged:
            return public_call(await self.repo.capability_call(owner, call_id))
        except UpstreamBusy:
            return await defer_unsent(self.services, owner, call, intent, busy=True)
        except DeferredBeforeSend:
            return await defer_unsent(self.services, owner, call, intent)
        except CapabilityOutcomeUnknown as exc:
            status = "unknown"
            intent["result"] = {"message": exc.message}
        except WorkbenchError as exc:
            status = "failed"
            intent["result"] = {"isError": True, "message": exc.message}
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "adapter_outcome_unknown call=%s type=%s",
                call_trace(str(call_id)),
                type(exc).__name__,
            )
            status = "unknown"
            intent["result"] = {
                "message": "Script submission outcome is unknown; it was not retried. Any created container is bounded by its execution deadline."
                if intent.get("execution_kind") in ("skill_script", "formal_script")
                else "External outcome is unknown. Check the provider before retrying."
            }
        return await self.finish_dispatch(owner, call, original_intent, intent, status)

    async def finish_dispatch(
        self,
        owner: str,
        call: dict[str, Any],
        original_intent: str,
        intent: dict[str, Any],
        status: str,
        *,
        recovered: bool = False,
    ) -> dict[str, Any]:
        call_id = call["id"]
        async with self.repo.transaction():
            await self.services.scope.lock_call(owner, call)
            current = await self.repo.capability_call(owner, call_id, lock=True)
            claim = current["detail"]
            if (
                intent.get("execution_kind") == "skill_script"
                and current["status"] == "dispatching"
            ):
                claim, intent = script_stops.merge_skill_stop(
                    claim, original_intent, intent
                )
            # The timeout sweep can race a real response. It never submits a new
            # request. Accept only this adapter's original, still unanswered claim.
            if (
                current["status"] not in ("dispatching", "unknown")
                or current["status"] == "unknown"
                and (
                    ("result" in current["detail"] and not recovered)
                    or status == "unknown"
                )
                or any(
                    current.get(k) != call.get(k)
                    for k in (
                        "session_id",
                        "call_key",
                        "digest",
                        "parent_call_id",
                        "attempt_id",
                        "task_id",
                        "interaction_id",
                    )
                )
                or digest(claim) != original_intent
            ):
                return public_call(current)
            if call.get("task_id") and call.get("attempt_id"):
                from app.application.workbench.delegation_receipts import record_late
                from app.domain.workbench.states import ATTEMPT_TERMINAL, TASK_TERMINAL

                settled_task = await self.repo.get_task(call["task_id"])
                settled_attempt = await self.repo.get_attempt(call["attempt_id"])
                if (
                    settled_task["state"] in TASK_TERMINAL
                    or settled_attempt["status"] in ATTEMPT_TERMINAL
                ):
                    await record_late(
                        self.repo,
                        settled_task,
                        settled_attempt,
                        call_id,
                        status,
                        intent["result"],
                    )
            await self.repo.update_call(owner, call_id, status, intent)
            if intent.get("execution_kind") == "formal_method_model":
                from app.application.workbench.formal_method_calls import (
                    FormalMethodCalls,
                )

                await FormalMethodCalls(self.services).record_outcome(owner, call)
            await self.repo.append_event(
                session_id=call["session_id"],
                task_id=call.get("task_id"),
                attempt_id=call.get("attempt_id"),
                kind="tool",
                event_type="capability/action_completed",
                payload={"call_id": call_id, "status": status},
            )
        return public_call(await self.repo.capability_call(owner, call_id))

    async def stop_action(self, owner: str, call_id: str) -> dict[str, Any]:
        """The owner's original action card can stop a script or an unsent standalone wait."""
        from app.application.workbench.commission_control import close_unsent_call
        from app.domain.workbench.upstream_capacity import queue_control

        call = await self.repo.capability_call(owner, call_id)
        if call["detail"].get("execution_kind") in (
            "formal_script",
            "registry_script",
            "skill_script",
        ):
            await script_stops.request_stop(self.services, owner, call)
        else:
            async with self.repo.transaction():
                await self.services.scope.lock_call(owner, call)
                current = await self.repo.capability_call(owner, call_id, lock=True)
                if current["status"] == "not_dispatched":
                    return public_call(current)
                if queue_control(current) != "cancel_wait":
                    raise CapabilityError(
                        "This action cannot be stopped from this receipt"
                    )
                await close_unsent_call(self.repo, owner, current)
        return public_call(await self.repo.capability_call(owner, call_id))

    async def reconcile_scripts(self) -> None:
        """Runner-owned receipt collection, cancellation and recovery; never retry execution."""
        if self.services.script_executor is None:
            return
        from app.application.workbench import metered_script_receipts

        await metered_script_receipts.reconcile(self.services)
        await skill_script_receipts.reconcile(self.services)
