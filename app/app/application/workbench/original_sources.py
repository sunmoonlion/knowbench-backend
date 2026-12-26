"""Reconstruct the approved source before every handoff, including trial admission."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.workbench import skill_use
from app.application.workbench.call_policy import authorize_operation
from app.application.workbench.lookup_receipts import paired_proof, web_proof
from app.application.workbench.tool_registry import registered_call
from app.domain.workbench.browser_operations import FileListing, ReadForm
from app.domain.workbench.call_approval import action_digest
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import NotFound
from app.domain.workbench.formal_method_generated import (
    FileManifestFields,
    ManifestLabels,
)
from app.domain.workbench.link_operations import Begin
from app.domain.workbench.program_inbox import (
    RETENTION_MINUTES,
    Destination,
    OriginalReceipt,
    OriginalTarget,
    PairedOriginalTarget,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


@dataclass(frozen=True)
class PairedSource:
    request: Begin
    receipt_digest: str


async def original_source(
    svc: Capabilities, owner: str, call: dict[str, Any]
) -> tuple[OriginalReceipt, PairedSource | ReadForm]:
    from app.application.workbench.source_tasks import trial_sandbox

    decision = call.get("business_decision") or {}
    intent = call["detail"]
    operation = intent.get("operation") or {}
    sid = call["session_id"]
    result = intent.get("result") or {}
    if (
        call["status"] != "succeeded"
        or call.get("kind") != "tool"
        or not call.get("interaction_id")
        or decision.get("status") != "consumed"
        or decision.get("choice") != "accept"
        or not decision.get("answer_id")
        or call.get("connection_id") != call.get("source_asset_id")
        or call.get("task_id")
        or call.get("parent_call_id")
        or not call.get("connection_id")
        or intent.get("method")
        or intent.get("execution_kind")
        or not (operation.get("browser") or operation.get("local"))
        or (intent.get("invocation") or {}).get("session_id") != sid
        or call["digest"] != action_digest(intent)
        or result.get("isError") is not False
    ):
        raise NotFound("Verified original not found")
    selected = await svc.repo.capability_runtime_by_session(sid)
    if (
        not selected
        or str(selected["owner_actor_id"]) != owner
        or selected["revision"] != intent["selection_revision"]
    ):
        raise CapabilityError("Original operation selection changed")
    asset = await svc.repo.capability_asset(owner, call["connection_id"])
    if (
        asset["status"] != "active"
        or asset["revision"] != intent["revision"]
        or asset["detail"]["auth"] != "none"
    ):
        raise CapabilityError("Original connection changed")
    registered = registered_call(asset, intent)
    policy = authorize_operation(
        registered,
        intent["arguments"],
        operations=svc.operations,
        operation_digest=operation.get("policy_digest"),
        paired=asset["detail"].get("paired"),
    )
    registered_op = svc.operations.require(registered)
    binding = registered_op.local or registered_op.browser
    if (
        not policy.requires_approval
        or policy.operation != operation
        or not binding
        or not isinstance(binding.form.format, ManifestLabels)
        or registered.descriptor_digest != call["registration_digest"]
    ):
        raise CapabilityError("File operation is no longer approved")
    if "skill_basis" in intent:
        await skill_use.verify_original_read(
            svc.repo, owner, selected["detail"], intent, registered
        )
    key = binding.key(intent["arguments"])
    data = result.get("structuredContent")
    if (
        not isinstance(data, dict)
        or data.get(binding.argument_field) != key
        or set(data) != {binding.argument_field, binding.result_field}
    ):
        raise CapabilityError("Invalid source evidence")
    try:
        file = FileListing.model_validate(data[binding.result_field])
    except ValueError:
        raise CapabilityError("Unverified file listing") from None
    if not svc.cipher:
        raise CapabilityError("Temporary storage is unavailable")
    sandbox = await trial_sandbox(svc.repo, owner)
    destination = Destination(
        call_id=call["id"],
        session_id=sid,
        key=key,
        file=file,
        workspace=sandbox["id"],
        workspace_revision=sandbox["provision_revision"],
        purpose="personal_program_trial",
        retention_minutes=RETENTION_MINUTES,
    ).model_dump()
    if local := registered_op.local:
        paired = asset["detail"].get("paired")
        if (
            not paired
            or paired != operation.get("paired")
            or asset["detail"].get("account_label") != intent.get("account_label")
            or local.preview() != operation.get("local")
        ):
            raise CapabilityError("Check the approved Link identity")
        request, proof = await paired_proof(
            svc.repo, owner, call, intent, local, paired
        )
        generation = request.generation
        scope = operation["local"]
        target = PairedOriginalTarget(
            **destination,
            location=local.location,
            source=scope["source"],
            application_version=scope["application_version"],
            device_id=UUID(request.device_id),
            account=request.task.account,
        )
        source = PairedSource(request, proof)
    elif (
        (web := registered_op.browser)
        and isinstance(web.form.format, FileManifestFields)
        and svc.browser_executor
    ):
        generation, proof = web_proof(call.get("browser_steps"))
        target = OriginalTarget(
            **destination, site=web.form.entry, path=web.form.format.path
        )
        source = web.form
    else:
        raise CapabilityError("Original source unavailable")
    basis = digest(
        [
            "program-input",
            owner,
            call["digest"],
            str(call["interaction_id"]),
            decision["answer_id"],
            generation,
            proof,
            target.model_dump(mode="json"),
        ]
    )
    return OriginalReceipt(status="available", target=target, basis=basis), source
