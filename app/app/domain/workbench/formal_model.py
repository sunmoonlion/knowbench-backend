"""Identity and bounded execution rules for a model incubation probe."""

from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_execution import snapshot_for_task
from app.domain.workbench.projects import CODEX_VERSION

PROBE_PASSIVE_ITEMS = ("agentMessage", "reasoning", "userMessage")
PROBE_TOOL = "formal_probe_call"
PROBE_SERVER = "sunmoon_capabilities"
PROBE_ISOLATION = f"codex-{CODEX_VERSION}/formal-probe-v1"
_PREVIOUS_PROBE_CONFIG = {
    "features.shell_tool": False,
    "features.multi_agent": False,
    "features.apps": False,
    "features.goals": False,
    "features.default_mode_request_user_input": False,
    "web_search": "disabled",
}


PROBE_CONFIG = {**_PREVIOUS_PROBE_CONFIG, "features.view_image": False}


def approved_probe_model(request, snapshot, observed: set[str]) -> bool:
    """Only the trial's approved executor may account for this turn."""
    approval = snapshot.models
    return (
        approval is not None
        and approval == request.execution.models
        and set(approval.roles) == {"executor"}
        and observed == {approval.roles["executor"].model}
    )


def verified_probe_profile(evidence: dict) -> bool:
    # Frozen methods carry the exact profile observed when their test ran.
    version = evidence.get("codex_version")
    if version == CODEX_VERSION:
        config = PROBE_CONFIG
    elif version == "0.155.1":
        config = _PREVIOUS_PROBE_CONFIG
    else:
        return False
    return (
        evidence.get("version") == f"codex-{version}/formal-probe-v1"
        and evidence.get("applied_config") == config
    )


def model_call_key(task_id: str) -> str:
    return "formal-model:" + task_id + ":direct"


def is_probe_call(intent: dict) -> bool:
    return intent.get("execution_kind") == "formal_probe" or (
        intent.get("execution_kind") == "formal_script" and "extraction_event" in intent
    )


def probe_reply(call: dict) -> dict:
    """Extraction ends at the argument boundary. Only the host consumes script IO."""
    from app.domain.workbench.skill_execution import observed_status, public_result

    reply: dict = {"call_id": str(call["id"]), "status": observed_status(call)}
    detail = call["detail"]
    if detail.get("execution_kind") == "formal_probe":
        reply["result"] = public_result(detail.get("result"), call["id"])
    return reply


def probe_context(intent: dict) -> dict:
    return intent.get("formal_host") or intent.get("formal_probe") or {}


def probe_event(intent: dict):
    event = intent.get("extraction_event", intent.get("arguments"))
    if not isinstance(event, dict):
        raise CapabilityError("Tool event has no arguments")
    return event


def model_intent_digest(intent: dict) -> str:
    return digest(
        {
            k: v
            for k, v in intent.items()
            if k not in ("approval_token", "authorization", "result")
            and not (
                k == "script_cleanup_pending"
                and intent.get("execution_kind") == "formal_script"
            )
        }
    )


def validate_model_call(task: dict, attempt: dict, call: dict) -> None:
    snapshot = snapshot_for_task(task)
    intent = call["detail"]
    context = probe_context(intent)
    if snapshot.program_excerpt:
        from app.domain.workbench.program_extraction import program_trace

        try:
            program_trace(snapshot, intent)
        except ValueError as exc:
            raise CapabilityError(
                "Program arguments or receipt citations changed"
            ) from exc
        if intent.get("execution_kind") != "formal_script" or "formal_probe" in intent:
            raise CapabilityError("Extraction requires an isolated program")
    elif (
        "extraction_event" in intent
        or "formal_host" in intent
        or digest(intent.get("arguments")) != digest(snapshot.arguments)
    ):
        raise CapabilityError("Model invocation differs from the authorized case")
    invocation = call["detail"].get("invocation") or {}
    source = snapshot.draft.source
    refs = attempt.get("refs") or {}
    if (
        not snapshot.uses_probe
        or source is None
        or call.get("kind") != "tool"
        or call.get("origin") != "managed"
        or not is_probe_call(intent)
        or str(call.get("owner_actor_id")) != str(task["owner_actor_id"])
        or str(call.get("session_id")) != str(task["session_id"])
        or str(call.get("task_id")) != str(task["id"])
        or str(call.get("attempt_id")) != str(attempt["id"])
        or context
        != {
            "task_id": str(task["id"]),
            "attempt_id": str(attempt["id"]),
            "snapshot_digest": task["pack_digest"],
            "slot": "direct",
            "method_id": str(snapshot.method_id),
            "run_id": str(snapshot.run_id),
            "case_id": snapshot.case_id,
            "repetition": snapshot.repetition,
            "source_digest": source.fingerprint(),
        }
        or invocation.get("session_id") != str(task["session_id"])
        or invocation.get("thread_id") != task.get("thread_id")
        or invocation.get("turn_id") != refs.get("runtime_turn_id")
        or invocation.get("server") != PROBE_SERVER
        or not isinstance(invocation.get("call_id"), str)
        or invocation.get("key")
        != digest(
            [
                invocation.get("session_id"),
                invocation.get("thread_id"),
                invocation.get("turn_id"),
                PROBE_SERVER,
                invocation.get("call_id"),
            ]
        )
        or (refs.get("formal_model_probe") or {}).get("invocation_key")
        != invocation.get("key")
        or call.get("call_key") != model_call_key(str(task["id"]))
        or not call.get("parent_call_id")
        or call["digest"] != model_intent_digest(call["detail"])
    ):
        raise CapabilityError("Formal model invocation evidence differs from its test")


@dataclass
class FormalProbeGuard:
    remaining: Decimal
    failure: str | None = None
    seen: set[str] = field(default_factory=set)

    def observe(self, item):
        kind = item.get("type")
        if kind != "mcpToolCall":
            if kind not in PROBE_PASSIVE_ITEMS:
                self.failure = "unexpected_tool"
            return
        if item.get("server") != PROBE_SERVER or item.get("tool") != PROBE_TOOL:
            self.failure = "unexpected_tool"
            return
        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id:
            self.failure = "invalid_tool_identity"
            return
        self.seen.add(call_id)
        if len(self.seen) > 1:
            self.failure = "method_call_limit"

    def usage(self, cost):
        if cost is None:
            self.failure = "model_cost_unknown"
        elif Decimal(str(cost)) >= self.remaining:
            self.failure = "budget_limit"
