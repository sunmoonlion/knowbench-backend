"""Resolve a short-lived resource link without selecting a different task or attempt."""

from uuid import UUID

from app.application.workbench.commission_view import task_location
from app.application.workbench.execution_plan import display_for_task
from app.application.workbench.resource_grants import search
from app.application.workbench.resource_history import detail
from app.application.workbench.resource_permissions import resource_page
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound
from app.domain.workbench.resource_grants import GrantFilters
from app.domain.workbench.resource_returns import (
    ResourceLocation,
    ResourceReturn,
    ResourceTarget,
)


def _require(valid):
    if not valid:
        raise NotFound("Resource return unavailable")


async def _check(svc, owner, subject, target: ResourceTarget):
    repo = svc.repo
    tid = str(target.task_id)
    location = await task_location(repo, owner, tid)
    _require(
        location["kind"] == "expert"
        and location["commission_id"]
        and location["project_id"]
        and location["session_id"] == str(target.session_id)
    )
    task = await repo.get_task(tid, owner_actor_id=owner)
    usage = grant = None
    if target.basis == "usage":
        usage = await detail(repo, owner, target.target_id)
        _require(
            usage.task_id == target.task_id
            and str(usage.project_id) == location["project_id"]
            and usage.session_id == target.session_id
            and usage.attempt_id == target.attempt_id
            and usage.scene == "expert"
        )
        # Approval can issue an authorization after this locator was created.
        # Pin the resource and original call, then always load its current receipt.
        pin = usage.model_dump(
            mode="json",
            include={
                "record_id",
                "asset_id",
                "step",
                "version",
                "at",
                "evidence",
                "decision_id",
                "reference",
                "action",
                "resource",
            },
        )
    else:
        _require(target.attempt_id is None)
        granted = await search(
            svc,
            owner,
            subject,
            GrantFilters(
                term="",
                version=None,
                cursor=None,
                basis=target.basis,
                grant_id=target.target_id,
                task_id=target.task_id,
                view="all",
            ),
        )
        _require(len(granted.items) == 1)
        grant = granted.items[0]
        _require(
            grant.session_id == target.session_id and grant.task_id == target.task_id
        )
        pin = [
            grant.revision,
            grant.decided_at.isoformat() if grant.decided_at else None,
            sorted(
                (str(p.asset_id), p.context or "", p.entry or "", p.version or "")
                for p in grant.paths
            ),
        ]
    values = {
        **target.model_dump(mode="json"),
        "actor_id": str(owner),
        "project_id": location["project_id"],
        "commission_id": str(location["commission_id"]),
    }
    fingerprint = digest(
        [values, task["pack_digest"], task["accepted_plan_version"], pin]
    )
    return values, fingerprint, task, usage, grant


async def issue(svc, owner, subject, target):
    async with svc.repo.transaction():
        values, fingerprint, *_ = await _check(svc, owner, subject, target)
        saved = await svc.repo.save_resource_return(
            {**values, "evidence_digest": fingerprint}
        )
        return ResourceLocation(**values, **saved)


async def _impact(svc, owner, task, usage, grant):
    page = await resource_page(svc, owner, str(task["id"]))
    contexts = {p.context for p in grant.paths if p.context} if grant else set()
    outputs = {
        output
        for group in page.requests
        for p in group.paths
        if p.context in contexts
        for output in p.delivery
    }
    if grant and grant.basis == "read":
        usage = await detail(svc.repo, owner, grant.grant_id)
        _require(
            usage.task_id == grant.task_id and usage.session_id == grant.session_id
        )
    pack = await display_for_task(svc.repo, task)
    for step in getattr(pack, "workflow", ()):
        if (
            usage and usage.step and step.step_id == usage.step
        ) or outputs.intersection(step.input_refs):
            if step.output_artifact:
                outputs.add(step.output_artifact)
    return page.closed, sorted(outputs)


async def resolve(
    svc, owner, subject, reference: UUID, project: UUID, session: UUID, commission: UUID
):
    row = await svc.repo.resource_return(owner, reference, project, session, commission)
    target = ResourceTarget.model_validate(
        {k: row[k] for k in ResourceTarget.model_fields}
    )
    values, check, task, usage, grant = await _check(svc, owner, subject, target)
    _require(row["evidence_digest"] == check)
    closed, deliveries = await _impact(svc, owner, task, usage, grant)
    now = await svc.repo.history_clock()
    _require(row["expires_at"] > now)
    return ResourceReturn(
        **values,
        reference=reference,
        expires_at=row["expires_at"],
        checked_at=now,
        state=task["state"],
        closed=closed,
        usage=usage,
        grant=grant,
        deliveries=deliveries,
    )
