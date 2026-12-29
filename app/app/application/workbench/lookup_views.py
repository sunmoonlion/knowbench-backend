"""A model may use the verified result it read to choose a second reviewed form.

The gateway supplies registered captions only. No site text, control handles or
Link screenshots become instructions. Every choice needs a new business approval.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.application.workbench.lookup_receipts import paired_proof, web_proof
from app.application.workbench.tool_invocation import ToolInvocation
from app.domain.workbench.call_approval import action_digest
from app.domain.workbench.capabilities import CapabilityError, digest, tool_key
from app.domain.workbench.errors import Forbidden
from app.domain.workbench.tool_operations import McpOperation

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


# No longer than a Link operation. Reading an old receipt does not refresh it.
MAX_VIEW_AGE = 300


def _controls(policy: McpOperation) -> dict[str, str]:
    if not policy.lookup:
        raise Forbidden("No reviewed lookup form")
    form = policy.lookup.form
    return {
        "tool": policy.tool_name,
        "input": form.textbox,
        "submit": form.button,
        "result": form.label,
    }


def _choices(
    svc: Capabilities,
    runtime: dict[str, Any],
    call: dict[str, Any],
    source: McpOperation,
) -> Iterator[McpOperation]:
    available = svc.gateway.runtime_tools(runtime)
    if not source.lookup:
        raise Forbidden("No verified lookup was approved")
    original = source.lookup.key(call["detail"]["arguments"])
    for policy in svc.operations.lookup_operations(source.service_url):
        binding = policy.lookup
        key = tool_key(call["connection_id"], policy.tool_name)
        spec = available.get(key)
        if (
            not spec
            or not binding
            or policy.location != source.location
            or policy.tool_name == source.tool_name
            or spec.get("revision") != call["detail"]["revision"]
            or spec.get("operation_digest") != policy.policy_digest
            or policy.resources[0].resource_role != source.resources[0].resource_role
            or (
                policy.local
                and (not source.local or policy.local.target != source.local.target)
            )
        ):
            continue
        try:
            policy.resolve({binding.argument_field: original})
        except CapabilityError:
            continue
        yield policy


async def _evidence(
    svc: Capabilities, owner: str, call: dict[str, Any], source: McpOperation
) -> dict[str, Any]:
    detail = call["detail"]
    decision = call.get("business_decision") or {}
    operation = detail["operation"]
    if (
        call["status"] != "succeeded"
        or decision.get("status") != "consumed"
        or decision.get("choice") != "accept"
        or not decision.get("answer_id")
        or call["digest"] != action_digest(detail)
        or source.policy_digest != operation["policy_digest"]
        or not source.lookup
        or detail.get("method")
        or detail.get("execution_kind")
    ):
        raise Forbidden("No verified lookup was approved")
    entry = None
    if source.browser:
        steps = call.get("browser_steps") or []
        generation, proof = web_proof(steps)
        entries = [
            s["proof"]
            for s in steps
            if s["generation"] == generation
            and s["event"] == "response"
            and s["step"] == 1
        ]
        if len(entries) != 1 or not entries[0]:
            raise Forbidden("Missing lookup entry")
        entry = entries[0]
        observed = datetime.fromisoformat(steps[-1]["recorded_at"])
        deadline = observed + timedelta(seconds=MAX_VIEW_AGE)
    elif source.local:
        request, proof = await paired_proof(
            svc.repo, owner, call, detail, source.local, operation["paired"]
        )
        generation = request.generation
        observed = datetime.fromisoformat(call["local_progress"]["recorded_at"])
        deadline = min(
            observed + timedelta(seconds=MAX_VIEW_AGE),
            datetime.fromtimestamp(request.task.expires, UTC),
        )
    else:
        raise Forbidden("Missing lookup binding")
    return {
        "call_id": call["id"],
        "generation": generation,
        "verified_at": observed.isoformat(),
        "valid_until": deadline.isoformat(),
        "result_label": source.lookup.form.label,
        "entry_digest": entry,
        "state": digest(
            [call["digest"], decision["answer_id"], detail["result"], proof]
        ),
    }


async def record_read(
    svc: Capabilities,
    selected: dict[str, Any],
    invocation: ToolInvocation,
    call: dict[str, Any],
    value: dict[str, Any],
) -> None:
    """Called inside verified_helper after checking the recipient and account."""
    detail = call["detail"]
    op = detail.get("operation") or {}
    if call["status"] != "succeeded" or not (op.get("browser") or op.get("local")):
        return
    runtime = selected["runtime"]
    source = svc.operations.require_source(
        op["data_transfer"]["destination"],
        detail["tool"]["name"],
        call["registration_digest"],
    )
    options = list(_choices(svc, runtime, call, source))
    if not options:
        return
    evidence = await _evidence(svc, selected["owner_actor_id"], call, source)
    # Context stays in this authenticated turn. Never accept a view key from a provider.
    read = {
        "observation": evidence,
        "read_id": invocation.key,
        "role": source.resources[0].resource_role,
        "resources": digest(op["resources"]),
        "choices": {p.tool_name: p.policy_digest for p in options},
    }
    reads = runtime.setdefault("view_reads", {})
    if reads.get(call["connection_id"]) != read:
        reads[call["connection_id"]] = read
        await svc.repo.capability_runtime(
            selected["owner_actor_id"], call["session_id"], runtime
        )
    value["result"]["view"] = {
        "verified": _controls(source),
        "valid_until": evidence["valid_until"],
        "choices": [_controls(p) for p in options] if _current(evidence) else [],
    }


def _current(observation: dict[str, Any]) -> bool:
    return datetime.now(UTC) < datetime.fromisoformat(observation["valid_until"])


def proposal(runtime: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any] | None:
    operation = intent.get("operation") or {}
    if not (operation.get("browser") or operation.get("local")):
        return None
    reads = runtime.get("view_reads", {})
    role = operation["resources"][0]["resource_role"]
    read = reads.get(intent["connection_id"])
    if not read or read["role"] != role:
        # An equivalent lookup on a second selected account cannot silently
        # discard the basis of this turn's decision. Read its own evidence first.
        if any(other["role"] == role for other in reads.values()):
            raise Forbidden("The lookup belongs to another connection")
        return None
    evidence = read["observation"]
    if (
        not _current(evidence)
        or read["resources"] != digest(operation["resources"])
        or read["choices"].get(intent["tool"]["name"]) != operation["policy_digest"]
    ):
        raise Forbidden("The requested target is outside the verified lookup")
    return {"read_id": read["read_id"], **evidence}


def require_current(runtime: dict[str, Any], intent: dict[str, Any]) -> None:
    basis = intent.get("view_basis")
    if basis and basis != proposal(runtime, intent):
        raise Forbidden("The reviewed page is no longer current")


async def verify(svc: Capabilities, owner: str, intent: dict[str, Any]) -> None:
    basis = intent.get("view_basis")
    if not basis:
        return
    call = await svc.repo.capability_call(owner, basis["call_id"])
    detail = call["detail"]
    source = svc.operations.require_source(
        detail["operation"]["data_transfer"]["destination"],
        detail["tool"]["name"],
        call["registration_digest"],
    )
    if (
        call["session_id"] != intent["invocation"]["session_id"]
        or call["connection_id"] != intent["connection_id"]
        or detail["revision"] != intent["revision"]
        or detail["selection_revision"] != intent["selection_revision"]
        or detail["invocation"]["result_recipient"]
        != intent["invocation"]["result_recipient"]
        or detail["purpose"] != intent["purpose"]
        or detail["operation"]["resources"] != intent["operation"]["resources"]
        or basis
        != {"read_id": basis["read_id"], **await _evidence(svc, owner, call, source)}
    ):
        raise Forbidden("The original lookup evidence changed")
