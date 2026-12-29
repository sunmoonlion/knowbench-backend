"""One authenticated model event, one owner decision, one isolated program call."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, TypedDict
from uuid import UUID, uuid4

from app.application.workbench import skill_use
from app.application.workbench.business_approval import (
    business_response,
    matches_business_request,
)
from app.application.workbench.ledger import Ledger
from app.application.workbench.program_environment_requests import pinned_image
from app.application.workbench.source_tasks import resolve, script_quote, trial_sandbox
from app.domain.workbench.capabilities import ActionDecision, CapabilityError, digest
from app.domain.workbench.conversation_programs import ProgramPick
from app.domain.workbench.errors import Forbidden, IdempotencyConflict, WorkbenchError
from app.domain.workbench.models import HandoverRequest, InteractionPrompt
from app.domain.workbench.program_execution import admit_program_input, program_outputs
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.script_contract_generated import ProgramImage
from app.domain.workbench.script_pricing import ScriptQuote
from app.domain.workbench.skill_execution import observed_status, public_call
from app.domain.workbench.skill_programs import ProgramUsage
from app.domain.workbench.source_tasks import PROGRAM_TURN, ProgramTurn, SourceTask
from app.domain.workbench.tool_registry import program_tool_key

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


class ToolDescription(TypedDict):
    name: str
    description: str
    inputSchema: dict[str, object]


class ProgramTool(TypedDict):
    execution_kind: Literal["conversation_program"]
    program: dict[str, object]
    tool: ToolDescription
    terms: str


@dataclass(frozen=True)
class TurnTerms:
    tool: ProgramTool
    choice: ProgramPick
    source: RegisteredSource
    image: ProgramImage | None
    quote: ScriptQuote
    destination: str


async def _terms(svc: Capabilities, owner: str, pin: dict[str, object]) -> TurnTerms:
    choice = ProgramPick.model_validate(pin)
    source = await resolve(svc.repo, owner, choice)
    contract = source.program_contract
    if (
        not contract
        or contract.caller_limit == "runtime"
        or bool(contract.alternatives) != (choice.entry_key is not None)
        or source.program_pin().model_dump()
        != choice.pin().model_dump(exclude={"control_revision", "entry_key"})
        or await svc.repo.program_epoch(owner, source) != choice.control_revision
    ):
        raise CapabilityError("Check the selected program and its version again")
    try:
        contract.resolve_entry(choice.entry_key)
    except ValueError as exc:
        raise CapabilityError("The selected program entry is unavailable") from exc
    image = await pinned_image(svc, owner, owner, source)
    quote = script_quote(svc)
    tariff = svc.operations.script_tariff
    if tariff is None or Decimal(quote["maximum"]) <= 0:
        raise CapabilityError("A confirmed execution limit is required")
    spec: ProgramTool = {
        "execution_kind": "conversation_program",
        "program": pin,
        "tool": {
            "name": program_tool_key(pin),
            "description": f"{source.name} v{source.version}. {contract.purpose} "
            "Run this exact program once with the owner's approval. Only the validated output is a result.",
            "inputSchema": contract.input_schema,
        },
        "terms": digest([quote, image.model_dump(mode="json") if image else None]),
    }
    return TurnTerms(spec, choice, source, image, quote, tariff.destination)


async def descriptor(
    svc: Capabilities, owner: str, pin: dict[str, object]
) -> ProgramTool:
    return (await _terms(svc, owner, pin)).tool


async def prepare(
    svc: Capabilities,
    owner: str,
    choices: Sequence[dict[str, Any]],
    tools: dict[str, dict],
    inputs: list[dict],
) -> list[dict[str, object]]:
    active = []
    for item in choices:
        if item["status"] != "active":
            continue
        pin = dict(item["pin"], scope=item["scope"])
        try:
            spec = await descriptor(svc, owner, pin)
        except (WorkbenchError, ValueError):
            inputs.append(
                {
                    "type": "text",
                    "text": "A selected program or its execution environment is unavailable. "
                    "Ask the owner to review the original selection. Do not run an alternative.",
                }
            )
            continue
        name = spec["tool"]["name"]
        if name in tools:
            raise CapabilityError("The selected program conflicts with another tool")
        tools[name] = dict(spec)
        active.append(pin)
    return active


async def _snapshot(
    svc: Capabilities,
    owner: str,
    session: dict[str, Any],
    selected: dict[str, Any] | None,
    pin: dict[str, object],
    invocation: dict[str, str],
    arguments: dict[str, object],
    cid: str,
    *,
    usage: ProgramUsage | None,
    lock: bool = True,
) -> SourceTask:
    if not selected:
        raise Forbidden("The program no longer belongs to this conversation turn")
    runtime = selected.get("runtime") or {}
    key = program_tool_key(pin)
    if (
        session["wheel"] != "user"
        or session.get("archived_at")
        or session.get("active_task_id")
        or session["kind"] not in ("chat", "work")
        or session.get("origin") not in (None, "direct_answer")
        or runtime.get("method")
        or runtime.get("formal_probe")
        or runtime.get("aborted")
        or runtime.get("status") != "applied"
        or selected["revision"] != runtime.get("selection_revision")
        or invocation["turn_id"] != runtime.get("turn_id")
        or invocation["thread_id"] != session["thread_id"]
        or invocation["session_id"] != str(session["id"])
        or invocation["server"] != "sunmoon_capabilities"
        or pin not in runtime.get("programs", ())
        or datetime.fromisoformat(runtime["expires_at"]) <= datetime.now(UTC)
    ):
        raise Forbidden("The program no longer belongs to this conversation turn")
    sandbox = await trial_sandbox(svc.repo, owner, lock=lock)
    if str(sandbox["id"]) != str(session["sandbox_id"]):
        raise Forbidden("The approved sandbox changed")
    terms = await _terms(svc, owner, pin)
    if digest(terms.tool) != digest(runtime.get("tools", {}).get(key)):
        raise Forbidden("The selected program or its execution terms changed")
    admit_program_input(
        terms.source, arguments, terms.image, entry_key=terms.choice.entry_key
    )
    evidence = None
    if usage:
        contract = terms.source.program_contract
        if not contract or not skill_use.supports_usage(
            runtime["tools"][key], runtime.get("packages")
        ):
            raise Forbidden("Skill usage is not available")
        evidence = await skill_use.program_basis(
            svc.repo,
            owner,
            runtime,
            invocation,
            usage,
            pin,
            terms.choice.entry_key or contract.entrypoint.path,
        )
    return SourceTask(
        owner=UUID(owner),
        session_id=session["id"],
        source=terms.source,
        program_epoch=terms.choice.control_revision,
        program_image=terms.image,
        arguments=arguments,
        quote=dict(terms.quote),
        budget_limit=Decimal(terms.quote["maximum"]),
        turn=ProgramTurn(
            skill=evidence,
            call_id=UUID(cid),
            selection=terms.choice,
            invocation=invocation,
            selection_revision=selected["revision"],
            runtime=runtime["token_hash"],
            sandbox=sandbox["id"],
            revision=sandbox["provision_revision"],
            scene=session["kind"],
            destination=terms.destination,
        ),
    )


def _subject(snap: SourceTask) -> dict[str, object]:
    turn = snap.turn
    contract = snap.source.program_contract
    if turn is None or contract is None:
        raise Forbidden("This approval requires an exact conversation program")
    return {
        **({"skill": turn.skill.model_dump(mode="json")} if turn.skill else {}),
        "approval_kind": "business",
        "capability_call_id": str(turn.call_id),
        "threadId": turn.invocation["thread_id"],
        "turnId": turn.invocation["turn_id"],
        "tool": program_tool_key(turn.selection.model_dump(mode="json")),
        "program": turn.selection.model_dump(mode="json"),
        "name": snap.source.name,
        "purpose": contract.purpose,
        "destination": turn.destination,
        "arguments": snap.arguments,
        "script_quote": snap.quote,
    }


async def request(
    svc: Capabilities,
    sid: str,
    token: str,
    key: str,
    args: dict[str, object],
    meta: object,
) -> dict[str, str]:
    invocation = await svc.gateway.verify_invocation(sid, token, key, args, meta)
    repo = svc.repo
    async with repo.transaction():
        owner = (await svc.gateway.runtime(sid, token))["owner_actor_id"]
        session = await svc.scope.conversation(owner, sid)
        selected = await repo.capability_selection(owner, sid, lock=True)
        spec = selected["runtime"].get("tools", {}).get(key, {})
        if spec.get(
            "execution_kind"
        ) != "conversation_program" or key != program_tool_key(spec["program"]):
            raise Forbidden("Program selection changed during the request")
        args, usage = skill_use.separate_usage(spec, selected["runtime"], args)
        prior = await repo.capability_call_by_invocation(owner, sid, invocation.key)
        if prior:
            detail = prior["detail"]
            if (
                detail.get("invocation") != invocation.snapshot()
                or (detail.get("program_turn") or {}).get("selection")
                != spec["program"]
                or _original_usage(detail.get("program_turn") or {}) != usage
                or digest(detail.get("arguments")) != digest(args)
                or detail.get("runtime") != selected["runtime"]["token_hash"]
            ):
                raise IdempotencyConflict(
                    "The same event cannot request another program action"
                )
            return {"call_id": prior["id"], "status": observed_status(prior)}
        cid = str(uuid4())
        snap = await _snapshot(
            svc,
            owner,
            session,
            selected,
            spec["program"],
            invocation.snapshot(),
            args,
            cid,
            usage=usage,
        )
        identity = snap.task_columns()["pack_digest"]
        prompt = InteractionPrompt(
            title="确认运行所选程序",
            question="请核对本次程序版本、输入、隔离执行位置和费用上限。批准仅适用于这一次调用。",
            options=[
                {"value": "accept", "label": "仅允许这次"},
                {"value": "decline", "label": "拒绝"},
            ],
            subject=_subject(snap),
        )
        iid, answer = await svc.actions.record_approval(sid, None, prompt, identity)
        row = await repo.add_call(
            dict(
                id=cid,
                owner_actor_id=owner,
                session_id=sid,
                kind="tool",
                origin="managed",
                call_key=invocation.key,
                interaction_id=iid,
                digest=identity,
                status="awaiting_approval",
                **snap.registration(),
                detail=dict(snap.script_intent(identity), approval_token=answer),
            )
        )
        if str(row["id"]) != cid:
            raise IdempotencyConflict("Program event already recorded")
        return {"call_id": cid, "status": "awaiting_approval"}


def _original_usage(turn: dict[str, Any]) -> ProgramUsage | None:
    if skill := turn.get("skill"):
        return ProgramUsage(skill_id=skill["skill_id"], use=skill["use"])
    return None


async def _current(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    session: dict[str, Any],
    selected: dict[str, Any] | None,
    *,
    lock: bool,
) -> tuple[SourceTask, dict[str, Any]]:
    detail = call["detail"]
    turn = detail["program_turn"]
    snap = await _snapshot(
        svc,
        owner,
        session,
        selected,
        turn["selection"],
        detail["invocation"],
        detail["arguments"],
        call["id"],
        usage=_original_usage(turn),
        lock=lock,
    )
    question = await svc.repo.get_interaction(
        str(call["interaction_id"]), owner_actor_id=owner, for_update=lock
    )
    if (
        not snap.matches_script_call(snap.task_columns(), call)
        or not matches_business_request(question, call, detail["approval_token"])
        or digest(question["prompt"]["subject"]) != digest(_subject(snap))
    ):
        raise Forbidden("Review the original program, parameters and approved price")
    return snap, question


async def approvable(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    session: dict[str, Any],
    selected: dict[str, Any] | None,
) -> bool:
    """Project the current choices. A read never creates a replacement selection."""
    try:
        _, question = await _current(svc, owner, call, session, selected, lock=False)
    except (WorkbenchError, ValueError):
        return False
    return question["status"] == "pending"


async def check(
    svc: Capabilities, owner: str, call: dict[str, Any], *, accepted: bool
) -> SourceTask:
    sid = call["session_id"]
    session = await svc.repo.get_session(sid, owner_actor_id=owner, for_update=True)
    selected = await svc.repo.capability_selection(owner, sid, lock=True)
    snap, question = await _current(svc, owner, call, session, selected, lock=True)
    if accepted and (
        question["status"] != "consumed"
        or str(question["responded_by"]) != owner
        or (question["response"] or {}).get("decision") != "accept"
    ):
        raise Forbidden("Check the original owner's approval for this program")
    return snap


async def decide(
    svc: Capabilities, owner: str, peek: dict[str, Any], body: ActionDecision
) -> dict[str, object]:
    repo = svc.repo
    async with repo.transaction():
        await repo.get_session(
            peek["session_id"], owner_actor_id=owner, for_update=True
        )
        call = await repo.capability_call(owner, peek["id"], lock=True)
        response = await business_response(repo, owner, call, body)
        if response is None:
            return public_call(call)
        accepted = body.decision == "accept"
        snap = await check(svc, owner, call, accepted=False) if accepted else None
        ledger = Ledger(repo)
        await ledger.respond_interaction(
            call["interaction_id"],
            token=body.token,
            response=response,
            target_state_version=body.target_state_version,
            owner_actor_id=owner,
            subject_digest=body.subject_digest,
        )
        if snap and snap.turn:
            made = await ledger.handover(
                HandoverRequest(
                    session_id=call["session_id"],
                    idempotency_key=str(call["id"]),
                    profile_id=PROGRAM_TURN,
                    original_input=snap.approved_input(),
                    budget_limit=snap.budget_limit,
                    budget_currency=snap.quote["currency"],
                ),
                owner_actor_id=owner,
                snapshot=snap,
            )
            if not made["created"]:
                raise IdempotencyConflict("Program already has an execution record")
            await repo.enqueue_command(
                session_id=call["session_id"],
                sandbox_id=str(snap.turn.sandbox),
                kind="task.drive",
                payload={"task_id": made["task_id"]},
            )
        await repo.update_call(
            owner,
            call["id"],
            "pending_dispatch" if accepted else "declined",
            call["detail"],
        )
        return public_call(await repo.capability_call(owner, call["id"]))


async def result(
    svc: Capabilities, selected: dict[str, Any], call: dict[str, Any]
) -> dict[str, object]:
    runtime = selected["runtime"]
    detail = call["detail"]
    if (
        str(selected["session_id"]) != call["session_id"]
        or detail.get("runtime") != runtime["token_hash"]
        or detail["invocation"]["turn_id"] != runtime.get("turn_id")
    ):
        raise Forbidden("This result belongs to a different turn")
    status = observed_status(call)
    output = None
    if status == "succeeded":
        snap = await check(svc, selected["owner_actor_id"], call, accepted=True)
        output = program_outputs(
            detail["result"], snap.source, snap.program_image, entry_key=snap.entry_key
        )
    return {"call_id": call["id"], "status": status, "result": output}
