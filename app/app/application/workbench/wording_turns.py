"""Offer, accept and verify one MCP explanation. A read cannot dispatch inference."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from app.application.workbench.bounded_turns import approved_quote, enqueue
from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.operation_labels import personal_definition, reference
from app.application.workbench.public_operations import complete_public
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.bounded_turn import MCP_WORDING
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.operation_labels import Correction
from app.domain.workbench.states import TASK_TERMINAL, TaskState
from app.domain.workbench.wording_turn import (
    Approval,
    Offer,
    Target,
    WordingReceipt,
    WordingTurn,
    identity,
)


def description(tool):
    content = tool.get("description", "")
    if not content.strip() or len(content) > 4000:
        raise CapabilityError("A concise, original description is required")
    return content


def fingerprint(grant):
    return digest(grant.model_dump(mode="json")) if grant else None


def approval_basis(owner, sandbox, scope, spec, route, grant_basis):
    """Rebuild exactly what was approved, including the provisioned sandbox revision."""
    definition = runtime.select()
    return digest(
        [
            MCP_WORDING,
            scope,
            spec.fingerprint,
            owner,
            str(sandbox["id"]),
            str(sandbox["provision_revision"]),
            definition.definition_id,
            definition.version,
            EXECUTOR.id,
            route,
            grant_basis,
        ]
    )


async def quote(svc, owner, scope, spec, grant=None):
    sandbox = await svc.repo.current_sandbox(owner, for_update=True)
    if not sandbox or not svc.instruction_service:
        raise CapabilityError("No approved execution account")
    engine = await svc.instruction_service(svc.formal_sources, owner)
    if grant:
        pin = {
            "provider": grant.provider,
            "model": grant.model,
            "credential_id": str(grant.credential_id),
        }
    else:
        pin = (await svc.repo.get_prefs(owner))["role_bindings"].get(EXECUTOR.id)
    chosen = await engine.account_quote(
        owner, {"sandbox_id": sandbox["id"]}, "CNY", pin=pin, role=EXECUTOR
    )
    # Freeze the approved account even when it came from the role default.
    route = {**chosen, "model_source": "task"}
    if Decimal(route["maximum"]) <= 0:
        raise CapabilityError("Check the current tariff")
    if grant and (
        str(grant.sandbox) != str(sandbox["id"])
        or str(grant.owner) != owner
        or grant.base_url != route["base_url"]
        or grant.credential_revision != route["credential_revision"]
    ):
        raise CapabilityError("Check maintenance authority")
    basis = approval_basis(owner, sandbox, scope, spec, route, fingerprint(grant))
    account = engine.credentials[route["credential_id"]]
    return route, basis, sandbox, account["connection_name"] or route["provider"]


async def result(repo, task):
    snap = WordingTurn.load(task)
    attempts = await repo.list_attempts(str(task["id"]))
    if len(attempts) > 1:
        raise CapabilityError("Check original usage")
    attempt = attempts[0] if attempts else None
    refs = attempt["refs"] if attempt else {}
    bill = refs.get("instruction_usage")
    sent = bool(refs.get("instruction_request"))
    state = "processing" if attempt else "queued"
    if task["state"] in TASK_TERMINAL:
        state = "failed"
        if task["state"] == TaskState.SUCCEEDED and bill:
            state = (
                "saved"
                if refs["formal_result"]["outputs"].get("saved")
                else "unchanged"
            )
    if sent and not bill:
        state = "unconfirmed"
    return WordingReceipt(
        operation_id=snap.request_id,
        task_id=task["id"],
        attempt_id=attempt["id"] if attempt else None,
        meter="measured" if bill else "pending" if sent else "not_called",
        state=state,
        estimated=bill["amount"] if bill else None,
        tokens=bill["tokens"] if bill else None,
        request_time=task["created_at"],
        revision=snap.request.revision,
        **{k: snap.quote[k] for k in ("currency", "maximum", "provider", "model")},
    )


async def personal(svc, owner, account, target: Target):
    """Review one live definition or fetch its receipt. Only an explicit approval can create a turn."""
    repo = svc.repo
    async with repo.transaction(independent=True):
        spec, asset, tool, label = await personal_definition(
            repo, owner, account, target
        )
        scope = identity(spec.service_id, spec.environment, target, owner, account)
        if not isinstance(target, Approval):
            history = await repo.wording_history(owner, account, asset["revision"])
            scope = history.get(target.descriptor_digest, scope)
        task = (await repo.wording_tasks([scope], owner=owner)).get(scope)
        if task:
            if (
                isinstance(target, Approval)
                and WordingTurn.load(task).request != target
            ):
                raise IdempotencyConflict("Check the original explanation request")
            return await result(repo, task)
        if label.source != "native":
            raise StaleStateVersion("Keep the existing explanation")
        content = description(tool.descriptor())
        route, basis, sandbox, name = await quote(svc, owner, scope, spec)
        if not isinstance(target, Approval):
            return Offer(
                basis=basis,
                description=content,
                role="executor",
                version=EXECUTOR.version,
                connection=name,
                destination=route["base_url"] + "/responses",
                price_as_of=route["as_of"],
                payer="personal_external",
                **{k: route[k] for k in ("provider", "model", "currency", "maximum")},
            )
        if target.basis != basis:
            raise StaleStateVersion("Review this model, operation and price again")
        if await repo.find_task_by_idempotency(
            tenant="default",
            owner_actor_id=owner,
            profile_id=MCP_WORDING,
            idempotency_key=str(target.operation_id),
        ):
            raise IdempotencyConflict(
                "This approval already belongs to another operation"
            )
        await repo.retain_account_contracts(spec, [tool.descriptor()])
        snapshot = WordingTurn(
            owner=UUID(owner),
            sandbox=sandbox["id"],
            quote=route,
            request=target,
            service=spec.service_id,
            service_basis=spec.fingerprint,
            environment=spec.environment,
            account=account,
            scope=scope,
            grant_id=None,
            grant_basis=None,
        )
        await enqueue(
            repo, snapshot, {"operation": str(target.operation_id), "scope": scope}
        )
        return await result(
            repo, (await repo.wording_tasks([scope], owner=owner))[scope]
        )


async def current(repo, snap):
    owner = str(snap.owner)
    request = snap.request
    if snap.account:
        if snap.grant_id or snap.grant_basis:
            raise CapabilityError("Personal input is not public")
        spec, asset, registration, label = await personal_definition(
            repo, owner, snap.account, request
        )
        tool = registration.descriptor()
    else:
        grant = repo.maintenance_grant()
        if (
            not grant
            or grant.grant_id != snap.grant_id
            or fingerprint(grant) != snap.grant_basis
            or grant.owner != snap.owner
            or grant.sandbox != snap.sandbox
            or not grant.allows(datetime.now(UTC))
            or str(grant.credential_id) != snap.quote["credential_id"]
            or grant.credential_revision != snap.quote["credential_revision"]
            or any(
                getattr(grant, k) != snap.quote[k]
                for k in ("model", "provider", "base_url", "currency")
            )
        ):
            raise CapabilityError("Maintenance authorization changed")
        spec = repo.public_wording_services().get(snap.service)
        if not spec or not await repo.lock_public_wording(spec):
            raise NotFound("Service unavailable")
        row, tools = await complete_public(repo, spec, request.revision, None)
        tool = next(
            (
                t
                for t in tools
                if t["name"] == request.name and digest(t) == request.descriptor_digest
            ),
            None,
        )
        if not tool:
            raise NotFound("Public definition unavailable")
        asset = None
        ref = reference(spec, row, request.name, request.descriptor_digest)
        label = (await repo.label_views(None, [ref])).get(request.name)
    if (
        spec.service_id != snap.service
        or spec.environment != snap.environment
        or spec.fingerprint != snap.service_basis
        or not label
        or label.source != "native"
        or snap.scope
        != identity(spec.service_id, spec.environment, request, owner, snap.account)
    ):
        raise StaleStateVersion("Definition or explanation changed")
    # Check both before releasing a model request and before publishing a late
    # response. A reconfigured sandbox can keep the same ID.
    sandbox = await repo.current_sandbox(owner, for_update=True)
    if not sandbox or request.basis != approval_basis(
        owner, sandbox, snap.scope, spec, snap.quote, snap.grant_basis
    ):
        raise CapabilityError("The approved explanation context changed")
    return spec, asset, description(tool)


async def approved_job(engine, owner, task, caller):
    snap = WordingTurn.load(task)
    _, _, content = await current(engine.repo, snap)
    route = await approved_quote(engine, owner, task, caller, snap, EXECUTOR)
    return route, snap.job(content)


async def apply_result(repo, task, output):
    """Store only an outcome in the task. Late or rejected text never becomes searchable."""
    snap = WordingTurn.load(task)
    wording = snap.validate_output(output)
    if not wording or not wording.purpose:
        return {"saved": False}
    try:
        spec, asset, _ = await current(repo, snap)
        body = Correction(
            operation_id=snap.request_id,
            revision=snap.request.revision,
            name=snap.request.name,
            descriptor_digest=snap.request.descriptor_digest,
            label_revision=0,
            wording=wording,
        )
        await repo.save_wording(
            spec,
            asset,
            str(snap.owner),
            body,
            "model",
            digest(["model", task["pack_digest"], wording.model_dump()]),
        )
    except (NotFound, StaleStateVersion, CapabilityError, IdempotencyConflict):
        return {"saved": False}
    return {"saved": True}
