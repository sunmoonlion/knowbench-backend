"""Bind one Link action to the exact approved call and the owner's selected device."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.oauth import BeforeSend
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.agent_service import relay_target
from app.application.workbench.link_discovery import discover
from app.application.workbench.link_lookup import TERMINAL, LocalReview, verify_receipt
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityOutcomeUnknown,
    digest,
)
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.link_operations import (
    Begin,
    Decision,
    LinkBinding,
    LocalKey,
    LocalReceipt,
    LocalTask,
    RecordedAction,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def route(
    repo: WorkbenchStore, owner: str, paired: dict[str, Any]
) -> tuple[str, str]:
    return await relay_target(
        repo,
        owner,
        paired["environment_id"],
        connected=True,
        expected_device=paired["device_id"],
    )


def snapshot(
    call: dict[str, Any],
    intent: dict[str, Any],
    binding: LinkBinding,
    user: str,
    device: str,
    *,
    issued: int | None = None,
) -> Begin:
    now = int(time.time()) if issued is None else issued
    try:
        task = LocalTask(
            relay_user=user,
            session_id=str(call["session_id"]),
            turn_digest=digest(
                [call["session_id"], intent.get("invocation"), call.get("attempt_id")]
            ),
            request_digest=call["digest"],
            permission_digest=digest(
                [
                    call["id"],
                    call.get("interaction_id"),
                    intent.get("business_approval_ref"),
                    intent["operation"],
                ]
            ),
            driver_digest=binding.driver_digest,
            driver_version=binding.driver_version,
            issued=now,
            expires=now + 300,
            purpose="verify_record",
            destination="original_question",
            cost="0",
            account=intent["account_label"],
            key=binding.key(intent["arguments"]),
            target=binding.target,
            form=binding.form,
        )
        key = LocalKey.for_task(UUID(str(call["id"])), device, 1, task)
        return Begin(**key.model_dump(), task=task)
    except ValueError as exc:
        raise CapabilityError("The approved local task is incomplete") from exc


def result_for(
    request: RecordedAction, receipt: LocalReceipt, operation: dict[str, Any]
) -> dict[str, Any]:
    verify_receipt(request, receipt)
    if receipt.status == "stopped":
        raise CapabilityError("Link stopped before verification")
    if receipt.status != "completed":
        raise CapabilityOutcomeUnknown("Check the original Link receipt")
    scope = operation["local"]
    return {
        "isError": False,
        "structuredContent": {
            scope["sends"]: request.task.key,
            scope["returns"]: receipt.model_dump()["value"],
        },
    }


async def record(
    repo: WorkbenchStore, owner: str, request: RecordedAction, receipt: LocalReceipt
) -> None:
    verify_receipt(request, receipt)
    action = await repo.link_action(owner, request.action_id)
    last = action["receipt"]
    public = receipt.model_dump()
    public["challenge"] = None
    sent = {
        event.stage.removesuffix("_sent")
        for event in receipt.events
        if event.stage.endswith("_sent")
    }
    if action["request"] != request.model_dump() or not sent.issubset(
        action["permitted"]
    ):
        raise CapabilityOutcomeUnknown("Unverified Link action or permission")
    if last:
        if last == public:
            return
        if (
            last["status"] in TERMINAL
            or last["revision"] >= receipt.revision
            or last["events"] != public["events"][: len(last["events"])]
        ):
            raise CapabilityOutcomeUnknown("The original Link receipt changed")
    await repo.save_link_receipt(request.action_id, public)


async def dispatch(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    connection: dict[str, Any],
    intent: dict[str, Any],
    before_send: BeforeSend,
) -> dict[str, Any]:
    repo = svc.repo
    detail = connection["detail"]
    policy = svc.operations.require_source(
        detail["url"], intent["tool"]["name"], call["registration_digest"]
    )
    binding = policy.local
    operation = intent["operation"]
    paired = detail.get("paired")
    if (
        not binding
        or not paired
        or paired != operation.get("paired")
        or detail.get("account_label") != intent["account_label"]
        or detail["auth"] != "none"
        or policy.policy_digest != operation["policy_digest"]
        or binding.preview() != operation["local"]
        or call.get("read_scope_key")
    ):
        raise CapabilityError("The paired Link binding changed")
    service = svc.link_service
    if service is None:
        raise CapabilityError("Link unavailable")
    await discover(svc, owner, [policy], paired)
    await before_send()
    async with repo.transaction(independent=True):
        target = await route(repo, owner, paired)
        request = snapshot(call, intent, binding, *target)
        await repo.claim_link(owner, request)

    async def authorize() -> str:
        try:
            await svc.delivery.check_before_send(owner, call, intent)
            async with repo.transaction(independent=True):
                if await route(repo, owner, paired) != target:
                    return "revoke"
                action = await repo.link_action(owner, call["id"])
                return action["control"]
        except WorkbenchError:
            return "revoke"

    async def observe(receipt: LocalReceipt) -> None:
        async with repo.transaction(independent=True):
            await record(repo, owner, request, receipt)

    review = LocalReview(request, authorize, observe)

    async def decide(receipt: LocalReceipt) -> Decision | None:
        command = await review(receipt)
        if command and command.directive == "allow":
            if not receipt.pending:
                raise CapabilityOutcomeUnknown("Missing pending Link step")
            async with repo.transaction(independent=True):
                await repo.permit_link_step(
                    call["id"], receipt.pending, receipt.revision
                )
        return command

    try:
        receipt = await service.run_local(request, decide)
        if review.previous != receipt:
            raise CapabilityOutcomeUnknown("Missing Link receipt")
    except (WorkbenchError, ValueError, OSError, EOFError) as exc:
        # Once claimed, even a transport refusal may be a lost reply.
        raise CapabilityOutcomeUnknown(
            "Check the original Link action; no input was retried"
        ) from exc
    return result_for(request, receipt, operation)
