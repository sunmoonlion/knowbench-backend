"""One paid Responses request per isolated instruction Attempt.

Used by the authorized execution host. The outbound transport owns the provider key
and forwards only after the claim transaction has committed.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from copy import copy
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.workbench import ReadExcerpt, WorkbenchStore
from app.application.workbench.collaboration_runtime import check_review_rules
from app.application.workbench.default_agent import verify_instruction_duty
from app.application.workbench.instruction_models import resolve_models
from app.application.workbench.ledger import Ledger
from app.application.workbench.tokens import InstructionGateway
from app.application.workbench.trial_models import approved_trial, check_route
from app.domain.organization_delivery import ORGANIZE
from app.domain.workbench.ai_roles import EXECUTOR, Role, instruction_role
from app.domain.workbench.bounded_turn import (
    BOUNDED_TURNS,
    MCP_WORDING,
    PROGRAM_ASSISTANCE,
    SERVICE_ANSWER,
    SKILL_SUGGESTIONS,
)
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import Forbidden, IdempotencyConflict
from app.domain.workbench.formal_execution import (
    FormalTaskSnapshot,
    allows_instruction_turn,
    host_snapshot,
)
from app.domain.workbench.incubation_tools import TaskGrants
from app.domain.workbench.instruction_requests import (
    InstructionRoute,
    instruction_job,
    instruction_usage_cost,
    leaf_responses_body,
    quoted_prices,
    receipt_reused,
    verify_instruction_body,
)
from app.domain.workbench.ordinary_expert import ORDINARY_SOURCE
from app.domain.workbench.pricing import PriceList, PriceSource, Usage, resolve_prices
from app.domain.workbench.provider_url import validate_provider_base_url
from app.domain.workbench.states import ATTEMPT_TERMINAL, AttemptState, TaskState

if TYPE_CHECKING:
    from app.application.workbench.formal_methods import FormalMethods


async def gateway_binding(repo, owner: UUID, task_id: UUID, attempt_id: UUID):
    """Trusted host signs only the gateway and credential pinned when opening this Attempt."""
    await repo.get_task(str(task_id), owner_actor_id=str(owner))
    attempt = await repo.get_attempt(str(attempt_id))
    refs = attempt.get("refs") or {}
    gateway = refs.get("instruction_gateway")
    if str(attempt["task_id"]) != str(task_id) or not gateway:
        raise Forbidden("Attempt has no instruction gateway binding")
    quote = refs["instruction_quote"]
    return InstructionGateway(
        owner,
        task_id,
        attempt_id,
        UUID(gateway["sandbox"]),
        UUID(gateway["uid"]),
        UUID(quote["credential_id"]),
    ), quote


async def issue_instruction_ticket(
    repo, issuer, owner: UUID, task_id: UUID, attempt_id: UUID, *, gateway_uid: UUID
):
    """The trusted scheduler supplies the UID observed for the gateway receiving the ticket."""
    binding, _ = await gateway_binding(repo, owner, task_id, attempt_id)
    if binding.gateway != gateway_uid:
        raise Forbidden(
            "Cannot deliver the instruction ticket to a replacement gateway"
        )
    return issuer.instruction_ticket(binding)


class InstructionRequests:
    def __init__(
        self,
        formal: FormalMethods,
        owner: str,
        routes: tuple[InstructionRoute, ...],
        provider: str,
        model: str,
        prices: PriceList,
        default_url: str,
        credentials: Sequence[dict[str, Any]],
        read_excerpt: ReadExcerpt | None = None,
    ) -> None:
        self.read_excerpt = read_excerpt
        self.formal, self.repo = formal, formal.repo
        self.owner, self.routes = str(owner), routes
        self.provider, self.model = provider, model
        self.prices, self.default_base_url = prices, default_url
        self.credentials = {
            str(c["id"]): c for c in credentials if c["status"] == "active"
        }

    @classmethod
    async def for_account(
        cls,
        formal: FormalMethods,
        owner: str,
        *,
        routes: tuple[InstructionRoute, ...],
        provider: str,
        model: str,
        prices: PriceSource,
        default_url: str,
        read_excerpt: ReadExcerpt | None = None,
    ) -> InstructionRequests:
        # Do not narrow the catalog to a personal preference. The same host
        # must be able to recheck an earlier decision after preferences change.
        return cls(
            formal,
            owner,
            routes,
            provider,
            model,
            await resolve_prices(prices),
            default_url,
            await formal.repo.list_credentials(owner),
            read_excerpt,
        )

    def at_rates(self, quotes: Sequence[dict[str, Any]]) -> InstructionRequests:
        locked = copy(self)
        locked.prices = quoted_prices(quotes)
        return locked

    async def at_policies(self, policies: Iterable[str]) -> InstructionRequests:
        rates = await self.repo.instruction_rates(
            self.owner, [p.removeprefix("sha256:") for p in set(policies)]
        )
        # Historical plans without stored units can proceed only when the full
        # quote still matches their signed policy. Never replace a missing part.
        return self.at_rates(rates) if rates else self

    def is_default(self, quote: dict[str, Any]) -> bool:
        return (quote["provider"], quote["model"]) == (self.provider, self.model)

    def account_options(
        self, owner: str, session: dict[str, Any], currency: str
    ) -> list[dict[str, Any]]:
        """No secrets or locks. The selected physical row is locked again at claim."""
        if str(owner) != self.owner:
            raise CapabilityError("Instruction account owner changed")
        options = []
        for key, credential in self.credentials.items():
            scope = credential["sandbox_id"]
            if scope and str(scope) != str(session["sandbox_id"]):
                continue
            if not credential["base_url"] and credential["provider"] != self.provider:
                continue
            try:
                endpoint = validate_provider_base_url(
                    credential["base_url"] or self.default_base_url
                )
            except ValueError:
                continue
            for route in self.routes:
                if (
                    route.provider != credential["provider"]
                    or route.model not in credential["model_names"]
                    or route.base_url != endpoint
                ):
                    continue
                try:
                    quote = route.quote(self.prices)
                except (ValueError, CapabilityError):
                    continue
                if quote["currency"] == currency:
                    options.append({**quote, "credential_id": key})
        return options

    async def authority(
        self,
        owner: str,
        task: dict[str, Any],
        caller: str,
        *,
        grants: TaskGrants | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if task.get("pack_source") == ORGANIZE:
            from app.application.workbench.library_organization import (
                approved_job as library_job,
            )

            return await library_job(self, owner, task, caller)
        if task.get("pack_source") == SKILL_SUGGESTIONS:
            from app.application.workbench.skill_suggestions import (
                approved_job as suggestion_job,
            )

            return await suggestion_job(self, owner, task, caller)
        if task.get("pack_source") == PROGRAM_ASSISTANCE:
            from app.application.workbench.program_assistance import (
                approved_job as program_job,
            )

            return await program_job(self, owner, task, caller)
        if task.get("pack_source") == MCP_WORDING:
            from app.application.workbench.wording_turns import (
                approved_job as wording_job,
            )

            return await wording_job(self, owner, task, caller)
        if task.get("pack_source") == SERVICE_ANSWER:
            from app.application.workbench.service_answers import approved_job

            return await approved_job(self, owner, task, caller)
        if not allows_instruction_turn(task):
            raise CapabilityError("Unsupported instruction origin")
        snapshot = host_snapshot(task)
        if snapshot.dependencies:
            from app.application.workbench.instruction_leaf import approved_leaf

            return await approved_leaf(self, owner, task, caller, grants=grants)
        if not isinstance(snapshot, FormalTaskSnapshot):
            raise CapabilityError("Expected an instruction test")
        subject = await self.repo.subject_of_actor(owner)
        request, entry = await self.formal.prepare_instruction_trial(
            subject, snapshot.run_id, snapshot.arguments, caller=caller
        )
        if (
            request.draft != snapshot.draft
            or request.method_id != snapshot.method_id
            or snapshot.caller != "host"
        ):
            raise CapabilityError("Instruction task differs from its validated draft")
        session = await self.controlled_session(owner, task)
        svc, frozen = await approved_trial(self, snapshot.models, session)
        models = await resolve_models(
            svc,
            owner,
            session,
            task["budget"]["currency"],
            frozen=frozen,
        )
        quote = models.route(False)
        check_route(snapshot.models, EXECUTOR.id, quote)
        self.check_case_budget(task, quote)
        return {
            **quote,
            "caller": caller,
            "snapshot_digest": task["pack_digest"],
        }, instruction_job(request, entry, snapshot.arguments)

    async def controlled_session(
        self, owner: str, task: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self.repo.get_session(
            str(task["session_id"]), owner_actor_id=owner
        )
        if session["wheel"] != "runtime" or str(session["active_task_id"]) != str(
            task["id"]
        ):
            raise CapabilityError("Instruction task does not control its session")
        return session

    @staticmethod
    def check_case_budget(task: dict[str, Any], quote: dict[str, Any]) -> None:
        context = (task.get("original_input") or {}).get("client_context") or {}
        if context.get("entry") == "formal-method-execution" and Decimal(
            quote["maximum"]
        ) > Decimal(task["budget"]["limit"]):
            raise CapabilityError("Instruction route exceeds the frozen case budget")

    async def account_quote(
        self,
        owner: str,
        session: dict[str, Any],
        currency: str,
        *,
        pin: dict[str, Any] | None = None,
        role: Role = EXECUTOR,
    ) -> dict[str, Any]:
        if pin is None:
            pin = (await self.repo.get_prefs(owner))["role_bindings"].get(role.id)
            source = "personal" if pin else "default"
        else:
            source = pin.get("source", "task")
        matching = [
            q
            for q in self.account_options(owner, session, currency)
            if (
                all(q[k] == pin[k] for k in ("provider", "model", "credential_id"))
                if pin
                else self.is_default(q)
            )
        ]
        if len(matching) != 1:
            if matching:
                raise CapabilityError("Select an explicit model account")
            raise CapabilityError(
                "No active credential and tariff for this instruction route"
            )
        quote = matching[0]
        credential = await self.repo.model_request_credential(
            owner, quote["credential_id"]
        )
        if (
            not credential
            or credential["revision"]
            != self.credentials[quote["credential_id"]]["revision"]
            or credential["provider"] != quote["provider"]
            or quote["model"] not in credential["model_names"]
            or (
                credential["sandbox_id"]
                and str(credential["sandbox_id"]) != str(session["sandbox_id"])
            )
            or validate_provider_base_url(
                credential["base_url"] or self.default_base_url
            )
            != quote["base_url"]
        ):
            raise CapabilityError("Instruction account changed")
        return {
            **quote,
            "model_source": source,
            "credential_revision": credential["revision"],
            "role_version": role.version,
        }

    async def open(
        self,
        owner: str,
        task_id: str,
        *,
        caller: str,
        gateway_uid: UUID | None = None,
        managed: bool = False,
    ) -> str:
        async with self.repo.transaction(independent=True):
            task = await self.repo.get_task(
                task_id, owner_actor_id=owner, for_update=True
            )
            if not allows_instruction_turn(task):
                raise CapabilityError("Unsupported instruction origin")
            if (
                task.get("pack_source") not in BOUNDED_TURNS
                and host_snapshot(task).dependencies
            ):
                raise CapabilityError(
                    "Only the fixed-plan host may open an instruction leaf"
                )
            quote, _ = await self.authority(owner, task, caller)
            if (
                task["state"] != TaskState.QUEUED
                or task.get("cancel_requested_at")
                or await self.repo.list_attempts(task_id)
            ):
                raise IdempotencyConflict("Instruction task already started or closed")
            gateway = {}
            if gateway_uid is not None:
                session = await self.repo.get_session(
                    str(task["session_id"]), owner_actor_id=owner
                )
                gateway = {
                    "instruction_gateway": {
                        "uid": str(gateway_uid),
                        "sandbox": str(UUID(str(session["sandbox_id"]))),
                    }
                }
            ledger = Ledger(self.repo)
            opened = await ledger.open_attempt(
                task_id,
                step_id="direct",
                human_role="not_required",
                ai_role=instruction_role(None, purpose=task.get("pack_source")),
                step_version=task["pack_digest"],
                reserve=Decimal(quote["maximum"]),
                meta={
                    **gateway,
                    **(
                        {"instruction_unit": {"pending": True, "scope": "attempt"}}
                        if managed
                        else {}
                    ),
                    "instruction_quote": quote,
                    "instruction_output_version": 1,
                    "model": quote["model"],
                    "model_provider": quote["provider"],
                },
            )
            await ledger.attempt_transition(opened["attempt_id"], AttemptState.RUNNING)
            return opened["attempt_id"]

    async def claim(
        self,
        owner: str,
        task_id: str,
        attempt_id: str,
        *,
        caller: str,
        credential_id: str,
        turn_id: str,
        body: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        """The winning gateway receives the exact route and output-limited body once."""
        if not isinstance(turn_id, str) or not 0 < len(turn_id) <= 128:
            raise CapabilityError("Instruction request needs its observed turn")
        grants = (
            await self.formal.registry.task_grants(task_id, owner=owner)
            if caller == ORDINARY_SOURCE
            else None
        )
        async with self.repo.transaction(independent=True):
            task = await self.repo.get_task(
                task_id, owner_actor_id=owner, for_update=True
            )
            if (
                task["state"] != TaskState.RUNNING
                or task.get("cancel_requested_at")
                or str(task["active_attempt_id"]) != attempt_id
            ):
                raise CapabilityError("Instruction attempt is not active")
            if task.get("paused_at"):
                raise CapabilityError("The owner paused this instruction")
            attempt = await self.repo.get_attempt(attempt_id, for_update=True)
            refs = dict(attempt["refs"])
            if refs.get("instruction_request"):
                raise IdempotencyConflict("Instruction request already claimed")
            if refs.get("review_member"):
                await check_review_rules(self.repo, task)
            quote, job = await self.authority(owner, task, caller, grants=grants)
            verify_instruction_duty(refs, job)
            verify_instruction_body(body, job)
            if (
                attempt["status"] != AttemptState.RUNNING
                or refs.get("instruction_unit", {}).get("protocol_error")
                or refs.get("permission_revocation")
                or (
                    "instruction_unit" in refs
                    and refs.get("runtime_turn_id") != turn_id
                )
                or refs.get("runtime_turn_id") not in (None, turn_id)
                or refs.get("instruction_quote") != quote
                or credential_id != quote["credential_id"]
                or body.get("model") != quote["model"]
                or Decimal(attempt["budget_allocated"]["amount"])
                != Decimal(quote["maximum"])
            ):
                raise CapabilityError(
                    "Instruction request differs from its reserved route"
                )
            limit = body.get("max_output_tokens", quote["output_tokens"])
            if type(limit) is not int or not 0 < limit <= quote["output_tokens"]:
                raise CapabilityError("Instruction output exceeds its reserved limit")
            leaf = refs.get("kind") == "formal_orchestration_step"
            outgoing = (
                leaf_responses_body(job, quote["model"], limit)
                if leaf or task.get("pack_source") in BOUNDED_TURNS
                else {**body, "max_output_tokens": limit}
            )
            await self.repo.update_attempt(
                attempt_id,
                refs={
                    **refs,
                    "runtime_turn_id": turn_id,
                    "instruction_request": {
                        "turn_id": turn_id,
                        "digest": digest(outgoing),
                        "output_tokens": limit,
                        **({"job_digest": digest(job)} if leaf else {}),
                    },
                },
            )
        return quote["base_url"] + "/responses", outgoing

    async def receipt(
        self,
        owner: str,
        task_id: str,
        attempt_id: str,
        *,
        turn_id: str,
        response_id: str,
        usage: Usage,
        reported_model: str | None = None,
    ) -> None:
        await record_instruction_receipt(
            self.repo,
            owner,
            task_id,
            attempt_id,
            turn_id=turn_id,
            response_id=response_id,
            usage=usage,
            reported_model=reported_model,
        )


async def record_instruction_receipt(
    repo: WorkbenchStore,
    owner: str,
    task_id: str,
    attempt_id: str,
    *,
    turn_id: str,
    response_id: str,
    usage: Usage,
    reported_model: str | None = None,
) -> None:
    """Called only with complete provider usage. A lost response leaves the hold intact."""
    async with repo.transaction():
        await repo.get_task(task_id, owner_actor_id=owner, for_update=True)
        attempt = await repo.get_attempt(attempt_id, for_update=True)
        refs = dict(attempt["refs"])
        claim = refs.get("instruction_request")
        if (
            str(attempt["task_id"]) != task_id
            or not claim
            or claim["turn_id"] != turn_id
            or not isinstance(response_id, str)
            or not response_id.strip()
            or len(response_id) > 256
        ):
            raise IdempotencyConflict("Usage does not identify the claimed instruction")
        quote = refs["instruction_quote"]
        tokens = usage.as_json()
        amount = instruction_usage_cost(quote, claim, usage)
        bill = {
            "response_id": response_id,
            "turn_id": turn_id,
            "tokens": tokens,
            "amount": str(amount),
            **({"model": reported_model} if reported_model else {}),
        }
        previous = refs.get("instruction_usage")
        if previous is not None:
            if previous != bill:
                raise IdempotencyConflict("Conflicting instruction usage receipt")
            return
        # The task lock serializes both live and late receipts. Reject a sibling's
        # response before recording usage or releasing this attempt's reservation.
        if receipt_reused(await repo.list_attempts(task_id), attempt, response_id):
            raise IdempotencyConflict(
                "Instruction response already belongs to another attempt"
            )
        await repo.update_attempt(attempt_id, refs={**refs, "instruction_usage": bill})
        if attempt["status"] in ATTEMPT_TERMINAL:
            await Ledger(repo).turn_meter.record_late_cost(
                task_id,
                attempt_id=attempt_id,
                consumed=Decimal(bill["amount"]),
                tokens=tokens,
                turn_id=turn_id,
            )
