"""Read-only execution details, scoped to one visible receipt and its original turn."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.default_agent import Assignment
from app.application.workbench.instruction_evidence import instruction_charge
from app.application.workbench.script_budget import cost_proof
from app.domain.workbench.ai_roles import INTERACTOR, NO_AI, RoleUnavailable
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound, StaleStateVersion, WorkbenchError
from app.domain.workbench.formal_adapter import matches_retained_tool
from app.domain.workbench.formal_host import validate_host_call
from app.domain.workbench.review_routes import Identifier, RouteKey
from app.domain.workbench.source_tasks import PACK_SOURCE, SourceTask

_ACTIONS = {"command", "file_change", "permissions", "web_search", "question", "tool"}
_IDENTIFIER = TypeAdapter(Identifier)


OperationStatus = Literal[
    "awaiting_approval",
    "dispatching",
    "succeeded",
    "failed",
    "declined",
    "cancelled",
    "expired",
    "unknown",
]
_OPERATION_STATUS = TypeAdapter(OperationStatus)


class ExecutionEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_id: str
    session_id: str
    path: Literal["agent", "program", "unknown"] = "unknown"
    planned: RouteKey | None = None
    reported_model: str | None = None
    reported_provider: str | None = None
    reported_family: str | None = None
    enabled_tools: list[str] | None = None
    model_source: Literal["executor", "provider", "conflict"] | None = None
    calls: dict[str, int] | None = None
    operation_status: OperationStatus | None = None
    reported_tokens: int | None = None
    ledger_amount: str | None = None
    ledger_currency: str | None = None


def _label(value: object) -> str | None:
    if value is None:
        return None
    try:
        return _IDENTIFIER.validate_python(value, strict=True)
    except ValidationError:
        return None


def tool_snapshot(config: dict | None) -> list[str] | None:
    if not config:
        return None
    managed = config.get("mcp_servers.sunmoon_capabilities") or {}
    return tool_names(managed.get("enabled_tools"))


def tool_names(names: object) -> list[str] | None:
    if (
        not isinstance(names, list)
        or len(names) > 256
        or not all(_label(n) for n in names)
    ):
        return None
    return sorted(set(names))


def with_family(params: dict, families: dict[tuple[str, str], str]) -> dict:
    # Only capture a verified catalog match on a model/provider pair reported
    # by this turn. A later catalog edit must not change an old observation.
    clean = dict(params)
    clean.pop("reported_family", None)
    turn = params.get("turn")
    if isinstance(turn, dict):
        provider, model = _label(turn.get("modelProvider")), _label(turn.get("model"))
        if provider and model and (family := families.get((provider, model))):
            clean["reported_family"] = family
    return clean


def _dispatch(raw: object, target: str) -> Assignment | None:
    try:
        assigned = Assignment.model_validate(raw)
        assigned.require_role()
    except (ValidationError, RoleUnavailable):
        return None
    if assigned.definition_id != target or target != "knowbench.default":
        return None
    return assigned


def observe(result: ExecutionEvidence, records: list[dict], thread: str | None) -> None:
    # A plan, thread initialization, and a model used for pricing are not
    # observations of this turn. Do not fall back to them for old sessions.
    if not records or len(records) > 1000:
        return
    threads = {row["thread_id"] for row in records if row["thread_id"]}
    if len(threads) != 1 or (thread and thread not in threads):
        return
    models = set()
    providers = set()
    families = set()
    calls: dict[str, set[str]] = {}
    counts = []
    for row in records:
        if row.get("thread_id") not in threads:
            continue
        if row["type"] in {"turn/started", "turn/completed"}:
            if row.get("model"):
                models.add(row["model"])
            if row.get("provider") and row.get("model"):
                providers.add(row["provider"])
                if row.get("family"):
                    families.add(row["family"])
        elif row["type"] == "item/completed":
            action = row.get("action")
            if action in _ACTIONS and row.get("item_id"):
                calls.setdefault(action, set()).add(row["item_id"])
        elif row["type"] == "thread/tokenUsage/updated":
            tokens = row.get("tokens")
            total = tokens.get("total") if isinstance(tokens, dict) else None
            if type(total) is int and total >= 0:
                counts.append(total)
    if len(models) > 1 or len(providers) > 1 or len(families) > 1:
        result.model_source = "conflict"
    elif models and (model := _label(next(iter(models)))):
        result.reported_model = model
        result.reported_provider = _label(next(iter(providers), None))
        result.reported_family = _label(next(iter(families), None))
        result.model_source = "executor"
    if calls:
        result.calls = {key: len(ids) for key, ids in calls.items() if key in _ACTIONS}
    if counts:
        result.reported_tokens = sum(counts)


async def _conversation(
    repo: WorkbenchStore, owner: str, source: dict, result: ExecutionEvidence
):
    assigned = _dispatch(source["assignment"], source["agent_target"])
    if (
        not assigned
        or assigned.require_role() != INTERACTOR
        or assigned.human_role != "session_owner"
    ):
        return
    request, turn = source["request_id"], source["turn_id"]
    if not request or not turn:
        return
    record = await repo.accepted_request(owner, request)
    if (
        not record
        or str(record["session_id"]) != result.session_id
        or str(record["command_id"]) != source["command_id"]
        or record["ack_count"] != 1
        or record["turn_id"] != turn
        or record["dispatch_state"] in ("ready", "cancelled")
    ):
        return
    original = _dispatch(source.get("original"), source["agent_target"])
    if (
        not original
        or original.model_copy(
            update={"definition_version": assigned.definition_version}
        )
        != assigned
    ):
        return
    result.path = "agent"
    result.enabled_tools = tool_names(source.get("enabled_tools"))
    result.planned = assigned.planned_model
    observations = await repo.execution_observations(result.session_id, turn)
    if observations and source["model"] and source["thread_id"]:
        observations.append({**source, "type": "turn/started"})
    observe(result, observations, source["thread_id"])


def _operation_status(
    task: dict, attempt: dict, call: dict | None
) -> OperationStatus | None:
    """Keep the platform receipt separate from native items and task outcomes."""
    refs = attempt["refs"]
    tid = str(task["id"])
    if not call or call["id"] != refs.get("capability_call_id"):
        return None
    try:
        if task["pack_source"] == PACK_SOURCE:
            snapshot = SourceTask.load(task)
            expected = snapshot.script_intent(task["pack_digest"])
            if (
                snapshot.source.kind != "script"
                or call["parent_call_id"] is not None
                or task["original_input"]["input"]["approval_digest"]
                != task["pack_digest"]
                or attempt["step_id"] != "direct"
                or attempt["step_version"]
                != snapshot.source.digest.removeprefix("sha256:")
                or call["registration_id"] != str(snapshot.source.source_id)
                or call["registration_digest"] != snapshot.source.digest
                or call["call_key"] != "registry-source:" + tid
                or call["digest"] != digest([tid, expected])
                or any(call["detail"].get(k) != v for k, v in expected.items())
            ):
                return None
        else:
            if (
                call["parent_kind"] != "method"
                or call["parent_origin"] != "method"
                or not call["registration_digest"]
                or not call["registration_id"]
            ):
                return None
            if method := refs.get("method_call_id"):
                if call["parent_call_id"] != method:
                    return None
            elif call["ancestor_id"] is not None or call["parent_key"] != "task:" + tid:
                return None
            source = validate_host_call(task, attempt, call)
            if not matches_retained_tool(call, source):
                return None
        return _OPERATION_STATUS.validate_python(call["status"], strict=True)
    except (
        WorkbenchError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        StopIteration,
    ):
        # Old or incomplete evidence is not a reason to re-run a call.
        return None


async def _attempt_debit(
    repo: WorkbenchStore,
    task: dict,
    attempt: dict,
    call: dict | None,
    entries: list[dict],
) -> Decimal | None:
    """Check script metering separately from the attempt's own consumption."""
    if (attempt.get("refs") or {}).get("usage_pending"):
        return None
    own = [e for e in entries if str(e["attempt_id"]) == str(attempt["id"])]
    metered = [e for e in own if e.get("script_call_id")]
    standard = [
        e for e in own if not e.get("script_call_id") and e["entry"] == "consume"
    ]
    if not metered and not standard:
        return None
    consumed = (attempt.get("budget_consumed") or {}).get("amount")
    total = sum((e["amount"] for e in standard), Decimal(0))
    try:
        if (standard and consumed is None) or total != Decimal(
            str(consumed if consumed is not None else 0)
        ):
            return None
        if metered:
            if (
                not call
                or any(str(e["script_call_id"]) != call["id"] for e in metered)
                or sorted(e["entry"] for e in metered)
                not in (["consume", "reserve"], ["consume", "release", "reserve"])
            ):
                return None
            if task["pack_source"] == PACK_SOURCE:
                subject = {"script_quote": SourceTask.load(task).quote}
            elif (
                call.get("interaction_id")
                and call["detail"]["execution_kind"] == "formal_script"
            ):
                interaction = await repo.get_interaction(
                    str(call["interaction_id"]),
                    owner_actor_id=str(task["owner_actor_id"]),
                )
                if (
                    str(interaction["session_id"]) != str(task["session_id"])
                    or str(interaction["task_id"]) != str(task["id"])
                    or str(interaction["attempt_id"]) != str(attempt["id"])
                    or interaction["kind"] != "tool_approval"
                    or interaction["subject_digest"] != call["digest"]
                ):
                    return None
                subject = interaction["prompt"]["subject"]
            else:
                return None
            proof = await cost_proof(repo, call, subject)
            charge = next(e for e in metered if e["entry"] == "consume")
            if proof["quote"]["currency"] != task["budget"]["currency"] or charge[
                "amount"
            ] != Decimal(proof["amount"]):
                return None
            total += charge["amount"]
        return total if total.is_finite() and total >= 0 else None
    except (
        WorkbenchError,
        ValueError,
        ArithmeticError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return None


async def _attempt(
    repo: WorkbenchStore, owner: str, source: dict, result: ExecutionEvidence
):
    task_id, attempt_id = str(source["task_id"]), str(source["attempt_id"])
    task = await repo.get_task(task_id, owner_actor_id=owner)
    attempt = await repo.get_attempt(attempt_id)
    refs = attempt.get("refs") or {}
    if (
        str(attempt["task_id"]) != task_id
        or str(attempt["session_id"]) != result.session_id
        or str(task["session_id"]) != result.session_id
        or source["role"] != attempt["role"]
        or source["step_id"] != attempt["step_id"]
        or source["assignment"] != refs.get("agent_dispatch")
    ):
        return
    if source["assignment"] is None:
        if not (
            source["role"] == "execute"
            and source["human_role"] == refs.get("human_role") == "not_required"
            and source["ai_role"] == refs.get("ai_role") == NO_AI
        ):
            return
        result.path = "program"
    else:
        assigned = _dispatch(source["assignment"], source["agent_target"])
        if not assigned or assigned.human_role != "not_required":
            return
        result.path = "agent"
        result.planned = assigned.planned_model
    entries = await repo.ledger_list(task_id)
    call = None
    if refs.get("capability_call_id"):
        call = await repo.attempt_operation(owner, task_id, attempt_id)
        result.operation_status = _operation_status(task, attempt, call)
    total = await _attempt_debit(
        repo, task, attempt, call if result.operation_status else None, entries
    )
    if total is not None:
        result.ledger_amount = format(total, "f")
        result.ledger_currency = task["budget"]["currency"]
    if result.path == "program":
        return
    result.enabled_tools = tool_names(refs.get("execution_tools"))
    settled = attempt.get("turn_ids") or []
    turn = refs.get("runtime_turn_id") or (settled[0] if len(settled) == 1 else None)
    if not turn or (settled and settled != [turn]):
        return
    if "instruction_quote" in refs:
        usage = refs.get("instruction_usage") or {}
        request = refs.get("instruction_request") or {}
        quote = refs["instruction_quote"]
        if (
            usage.get("response_id")
            and request.get("digest")
            and settled == [turn]
            and usage.get("turn_id") == request.get("turn_id") == turn
            and quote.get("model") == attempt["model"]
            and quote.get("provider") == attempt["model_provider"]
            and _label(usage.get("model")) is not None
            and not refs.get("usage_pending")
            and instruction_charge(task, attempt, entries)
        ):
            result.reported_model = _label(usage["model"])
            result.reported_provider = _label(attempt["model_provider"])
            result.model_source = "provider"
        return
    observe(
        result,
        await repo.execution_observations(result.session_id, turn),
        attempt.get("thread_id"),
    )


async def execution_evidence(
    repo: WorkbenchStore, session_id: str, source_id: str, owner: str
) -> ExecutionEvidence:
    await repo.get_session(session_id, owner_actor_id=owner)
    stamp = await repo.browser_event_scope(session_id, owner_actor_id=owner)
    source = await repo.execution_source(session_id, source_id, owner)
    if not source:
        raise NotFound("Execution receipt not found")
    result = ExecutionEvidence(session_id=session_id, source_id=source_id)
    if source["matches"] == 1:
        if source["type"] == "turn/accepted":
            await _conversation(repo, owner, source, result)
        else:
            await _attempt(repo, owner, source, result)
    if stamp != await repo.browser_event_scope(session_id, owner_actor_id=owner):
        raise StaleStateVersion("Conversation access changed")
    return result
