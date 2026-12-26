"""Offer, accept and verify one MCP explanation. A read cannot dispatch inference."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.bounded_turns import (
    approved_quote,
    enqueue,
    executor_quote,
    measured_turn,
)
from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.operation_labels import personal_definition, reference
from app.application.workbench.public_operations import complete_public
from app.domain.workbench.ai_roles import EXECUTOR
from app.domain.workbench.bounded_turn import MCP_WORDING
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.mcp_services import McpService
from app.domain.workbench.operation_labels import Correction
from app.domain.workbench.wording_turn import (
    Approval,
    MaintenanceGrant,
    Offer,
    Target,
    WordingReceipt,
    WordingTurn,
    grounded_wording,
    identity,
)

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities
    from app.application.workbench.instruction_requests import InstructionRequests


def description(tool: dict[str, Any]) -> str:
    content = tool.get("description", "")
    if not content.strip() or len(content) > 4000:
        raise CapabilityError("A concise, original description is required")
    return content


def fingerprint(grant: MaintenanceGrant | None) -> str | None:
    return digest(grant.model_dump(mode="json")) if grant else None


def approval_basis(
    owner: str,
    sandbox: dict[str, Any],
    scope: str,
    spec: McpService,
    route: dict[str, Any],
    grant_basis: str | None,
) -> str:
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


async def quote(
    svc: Capabilities,
    owner: str,
    scope: str,
    spec: McpService,
    grant: MaintenanceGrant | None = None,
) -> tuple[dict[str, Any], str, dict[str, Any], str]:
    pin = None
    if grant:
        pin = {
            "provider": grant.provider,
            "model": grant.model,
            "credential_id": str(grant.credential_id),
        }
    route, sandbox, name = await executor_quote(svc, owner, pin=pin)
    if grant and (
        str(grant.sandbox) != str(sandbox["id"])
        or str(grant.owner) != owner
        or grant.base_url != route["base_url"]
        or grant.credential_revision != route["credential_revision"]
    ):
        raise CapabilityError("Check maintenance authority")
    basis = approval_basis(owner, sandbox, scope, spec, route, fingerprint(grant))
    return route, basis, sandbox, name


async def result(repo: WorkbenchStore, task: dict[str, Any]) -> WordingReceipt:
    snap = WordingTurn.load(task)
    record, refs = await measured_turn(repo, task, snap)
    if record["state"] == "ready":
        record["state"] = (
            "saved" if refs["formal_result"]["outputs"].get("saved") else "unchanged"
        )
    return WordingReceipt.model_validate(record)


async def personal(
    svc: Capabilities, owner: str, account: UUID, target: Target
) -> Offer | WordingReceipt:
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


async def current(
    repo: WorkbenchStore, snap: WordingTurn
) -> tuple[McpService, dict[str, Any] | None, str]:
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


async def approved_job(
    engine: InstructionRequests, owner: str, task: dict[str, Any], caller: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    snap = WordingTurn.load(task)
    _, _, content = await current(engine.repo, snap)
    route = await approved_quote(engine, owner, task, caller, snap, EXECUTOR)
    return route, snap.job(content)


async def apply_result(
    repo: WorkbenchStore, task: dict[str, Any], output: dict[str, Any]
) -> dict[str, bool]:
    """Store only an outcome in the task. Late or rejected text never becomes searchable."""
    snap = WordingTurn.load(task)
    wording = snap.validate_output(output)
    if not wording:
        return {"saved": False}
    try:
        spec, asset, original = await current(repo, snap)
        wording = grounded_wording(wording, original)
        if not wording:
            return {"saved": False}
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
