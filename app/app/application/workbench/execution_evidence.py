"""Read-only execution details, scoped to one visible receipt and its original turn."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.collaboration_runtime import review_participant
from app.application.workbench.default_agent import Assignment
from app.application.workbench.instruction_evidence import (
    settled_instruction_model,
)
from app.application.workbench.review_route_evidence import isolated, review_route
from app.application.workbench.script_budget import cost_proof
from app.domain.billing_usage import UsageAck
from app.domain.workbench.ai_roles import (
    INTERACTOR,
    NO_AI,
    REVIEWER,
    RoleUnavailable,
    instruction_role,
)
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound, StaleStateVersion, WorkbenchError
from app.domain.workbench.formal_adapter import matches_retained_tool
from app.domain.workbench.formal_host import validate_host_call
from app.domain.workbench.instruction_requests import receipt_reused
from app.domain.workbench.review_routes import Identifier, RouteKey
from app.domain.workbench.source_tasks import PACK_SOURCE, SourceTask

_ACTIONS = {"command", "file_change", "permissions", "web_search", "question", "tool"}
_IDENTIFIER = TypeAdapter(Identifier)


OperationStatus = Literal[
    "awaiting_approval",
    "pending_dispatch",
    "not_dispatched",
    "dispatching",
    "succeeded",
    "failed",
    "declined",
    "cancelled",
    "expired",
    "unknown",
]
_OPERATION_STATUS = TypeAdapter(OperationStatus)


class BillingReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: UUID
    currency: Literal["CNY", "USD"]
    kind: Literal["conversation", "instruction", "script"]
    occurred: AwareDatetime


def _verified_receipt(row: dict) -> BillingReceipt | None:
    try:
        ack = UsageAck.model_validate(row["ack"])
        fact = row["fact"]
        if ack.reference != row["ref"] or ack.evidence != digest(
            [fact["kind"], str(row["ref"]), fact["stream"]]
        ):
            return None
        return BillingReceipt(
            reference=ack.reference,
            currency=fact["currency"],
            kind=fact["kind"],
            occurred=row["occurred"],
        )
    except (KeyError, ValidationError):
        return None


class ExecutionEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_id: str
    session_id: str
    path: Literal["agent", "program", "unknown"] = "unknown"
    planned: RouteKey | None = None
    reported_model: str | None = None
    reported_provider: str | None = None
    reported_family: str | None = None
    member: Literal["original", "separate"] | None = None
    isolation_check: Literal["verified", "unverified"] | None = None
    family_check: Literal["different", "same", "unverified", "model_changed"] | None = (
        None
    )
    enabled_tools: list[str] | None = None
    model_source: Literal["executor", "provider", "conflict"] | None = None
    calls: dict[str, int] | None = None
    operation_status: OperationStatus | None = None
    reported_tokens: int | None = None
    ledger_amount: str | None = None
    ledger_currency: str | None = None
    receipts: list[BillingReceipt] = Field(default_factory=list)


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
    # The executor can send usage before the acknowledgement is stored,
    # but a report preceding the user's request cannot belong to this turn.
    observations = await repo.execution_observations(
        result.session_id, turn, source["thread_id"], after_cursor=record["cursor"]
    )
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


def _member(
    receipt: dict, assigned: Assignment, attempt: dict
) -> Literal["original", "separate"] | None:
    # A continuation can retain an earlier work_id. Compare against the
    # assignment actually in force at opening, never the current default.
    try:
        prior = Assignment.model_validate(receipt.get("task_dispatch"))
        refs = attempt.get("refs") or {}
        role = assigned.require_role()
        if (
            prior.definition_id != assigned.definition_id
            or receipt["assignment"] != refs.get("agent_dispatch")
            or receipt["role"] != attempt["role"]
            or receipt["step_id"] != attempt["step_id"]
            or prior.definition_version != assigned.definition_version
            or prior.work_id != assigned.work_id
            or prior.collaboration != assigned.collaboration
            or prior.agent_id is not None
            or not prior.participant_id
            or prior.ai_role is not None
            or prior.role_version is not None
            or assigned.role_phase != refs.get("review_phase")
            or attempt["role"] not in ("execute", "judge", "acceptance")
            or (attempt["role"] in ("judge", "acceptance") and role != REVIEWER)
            or (
                "instruction_quote" in refs
                and role != instruction_role(assigned.role_phase)
            )
        ):
            return None
        member = refs.get("review_member")
        if member is None:
            return (
                "original" if prior.participant_id == assigned.participant_id else None
            )
        if (
            not isinstance(member, str)
            or not member
            or "instruction_quote" not in refs
            or (prior.collaboration and prior.collaboration.mode == "single")
            or assigned.participant_id == prior.participant_id
        ):
            return None
        return (
            "separate"
            if assigned.participant_id
            == review_participant(str(attempt["task_id"]), member)
            else None
        )
    except (ValueError, RoleUnavailable):
        return None


async def _review_families(
    repo: WorkbenchStore,
    task: dict,
    attempt: dict,
    entries: list[dict],
    result: ExecutionEvidence,
) -> None:
    route = review_route(task, attempt)
    if not route:
        return
    attempts = []
    if route.predecessors:
        attempts = await repo.list_attempts(str(task["id"]))
        result.isolation_check = (
            "verified" if isolated(attempts, attempt, route) else "unverified"
        )
    if route.compare:
        result.family_check = "unverified"
    if (
        not result.reported_model
        or result.operation_status != "succeeded"
        or not result.planned
        or result.planned.provider != result.reported_provider
    ):
        return
    if result.reported_model != result.planned.model:
        result.family_check = "model_changed"
        return
    result.reported_family = _label(route.family)
    if (
        not route.compare
        or not result.reported_family
        or not _label(route.producer_family)
    ):
        return
    # For a comparison, every required output needs a distinct completed
    # producer and its own matching supplier receipt. Do not use preferences.
    if result.isolation_check != "verified":
        return
    # Only compare against independently identified opening events of this work.
    events = await repo.list_task_events(str(task["id"]), types=("attempt/opened",))
    if receipt_reused(
        attempts, attempt, attempt["refs"]["instruction_usage"]["response_id"]
    ):
        return
    for slot in route.compare:
        candidates = [
            a for a in attempts if a["step_id"] == slot and a["status"] == "COMPLETED"
        ]
        if len(candidates) != 1:
            return
        producer = candidates[0]
        prior = review_route(task, producer)
        receipt = _label(settled_instruction_model(task, producer, entries))
        if (
            not prior
            or not receipt
            or prior.family != route.producer_family
            or receipt != producer.get("model")
            or str(producer["session_id"]) != result.session_id
        ):
            return
        openings = [e for e in events if str(e["attempt_id"]) == str(producer["id"])]
        if len(openings) != 1:
            return
        opening = await repo.execution_source(
            result.session_id, str(openings[0]["id"]), str(task["owner_actor_id"])
        )
        if not opening or opening["matches"] != 1:
            return
        assigned = _dispatch(opening["assignment"], opening["agent_target"])
        if (
            not assigned
            or assigned.human_role != "not_required"
            or not _member(opening, assigned, producer)
            or not assigned.planned_model
            or assigned.planned_model.model != receipt
            or assigned.planned_model.provider != producer.get("model_provider")
        ):
            return
        prev = await repo.attempt_operation(
            str(task["owner_actor_id"]), str(task["id"]), str(producer["id"])
        )
        if _operation_status(task, producer, prev) != "succeeded":
            return
        if receipt_reused(
            attempts, producer, producer["refs"]["instruction_usage"]["response_id"]
        ):
            return
    result.family_check = (
        "different" if result.reported_family != route.producer_family else "same"
    )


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
        member = _member(source, assigned, attempt)
        if not member:
            return
        result.member = member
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
        if model := _label(settled_instruction_model(task, attempt, entries)):
            result.reported_model = model
            result.reported_provider = _label(attempt["model_provider"])
            result.model_source = "provider"
            tokens = refs["instruction_usage"]["tokens"]
            if (
                isinstance(tokens, dict)
                and type(tokens.get("total")) is int
                and tokens["total"] >= 0
            ):
                result.reported_tokens = tokens["total"]
        await _review_families(repo, task, attempt, entries, result)
        return
    observe(
        result,
        await repo.execution_observations(
            result.session_id, turn, attempt.get("thread_id")
        ),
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
    if result.path != "unknown":
        result.receipts = [
            receipt
            for row in await repo.usage_origins(owner, event=source_id)
            if row["fact"]["session"] == session_id
            and (receipt := _verified_receipt(row))
        ]
    if stamp != await repo.browser_event_scope(session_id, owner_actor_id=owner):
        raise StaleStateVersion("Conversation access changed")
    return result


class UsageOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt: BillingReceipt
    session_id: UUID
    project_id: UUID | None
    kind: Literal["chat", "work", "expert"]
    archived: bool
    task_id: UUID | None
    attempt_id: UUID | None
    step: str | None
    execution: ExecutionEvidence | None


async def usage_origin(repo: WorkbenchStore, owner: str, reference: str) -> UsageOrigin:
    rows = await repo.usage_origins(owner, reference=reference)
    if len(rows) != 1 or not (receipt := _verified_receipt(rows[0])):
        raise NotFound("Usage receipt not found")
    row = rows[0]
    fact = row["fact"]
    session = fact["session"]
    stamp = await repo.browser_event_scope(session, owner_actor_id=owner)
    original = await repo.get_session(session, owner_actor_id=owner, visible_only=True)
    execution = None
    if row["opening"]:
        execution = await execution_evidence(repo, session, str(row["opening"]), owner)
        if receipt not in execution.receipts:
            execution = None
    if stamp != await repo.browser_event_scope(session, owner_actor_id=owner):
        raise StaleStateVersion("Conversation access changed")
    return UsageOrigin(
        receipt=receipt,
        session_id=session,
        project_id=fact["project"],
        kind=original["kind"],
        archived=row["archived"],
        task_id=fact["task"],
        attempt_id=fact["attempt"],
        step=fact["step"],
        execution=execution,
    )
