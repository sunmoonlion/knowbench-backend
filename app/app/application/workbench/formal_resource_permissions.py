"""Project ordinary path decisions and the exact grants on individual formal calls."""

from collections import Counter

from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.method_authorization import MethodAuthorization
from app.domain.workbench.resource_permissions import ResourcePath, ResourceRequest


async def formal_grants(repo, owner, task, calls, last, now, closed):
    from app.domain.workbench.ordinary_expert import ORDINARY_SOURCE

    if task.get("pack_source") == ORDINARY_SOURCE:
        from app.application.workbench.execution_permissions import execution_grants

        async for result in execution_grants(
            repo, owner, task, calls, last, now, closed
        ):
            yield result
        return
    task_id = str(task["id"])
    methods = {c["id"]: c for c in calls if c["kind"] == "method"}
    records = await repo.list_task_events(
        task_id, types=("method/permissionsConfirmed",)
    )
    for index, record in enumerate(records):
        approval = record["payload"]
        if not approval.get("action_digest"):
            continue
        original = MethodAuthorization.model_validate(approval["authorization"])
        cid = str(original.call_id)
        if cid not in methods or len(original.grants) != 1:
            continue
        grant = original.grants[0]
        if str(grant.recipient_call_id) != cid:
            continue
        children = [
            c
            for c in calls
            if c["parent_call_id"] == cid
            and c["digest"] == approval["action_digest"]
            and c["kind"] != "method"
        ]
        if len(children) != 1:
            continue
        call = children[0]
        live = await repo.method_authorization(owner, cid)
        if not live:
            continue
        current = MethodAuthorization.model_validate(live)
        ctx = digest([task_id, cid, grant.grant_id, call["id"]])
        status = "active"
        if current.revoked:
            status = "withdrawn"
        elif min(current.expires_at, grant.expires_at) <= now:
            status = "expired"
        elif current != original:
            status = "unverified"
        active = str(task.get("active_attempt_id")) == str(record["attempt_id"])
        key = digest(["formal", ctx])
        prior = last.get(ctx)
        path = ResourcePath(
            context=ctx,
            step_id=original.method_id,
            title=grant.requirement.data_transfer.purpose,
            index=index,
            delivery=[],
            depends_on=[],
            current=active,
            completed=call["status"] == "succeeded",
            status=status,
            last_decision=prior["operation_id"] if prior else None,
            expires_at=grant.expires_at,
            selected=None,
            actions=["withdraw"]
            if not closed and active and status == "active"
            else [],
            delegation_options=[],
            calls=dict(Counter(c["status"] for c in children)),
        )
        group = ResourceRequest(
            request_id=key,
            revision=digest([key, current.revision, task["control_revision"]]),
            requirements=[grant.requirement],
            options=[],
            suggested=None,
            skills={},
            paths=[path],
            deadline=grant.expires_at,
            waiting=False,
            fixed=True,
        )
        yield (
            group,
            {
                "formal": current,
                "action": call["id"],
                "original": original,
                "issued_at": record["created_at"],
                "asset_id": call.get("source_asset_id"),
                "effect": (call["detail"].get("operation") or {}).get("effect"),
            },
        )


async def withdraw_formal(repo, owner, task, scope, context):
    known = scope["formal"]
    raw = await repo.method_authorization(owner, str(known.call_id), lock=True)
    if not raw or MethodAuthorization.model_validate(raw) != known or known.revoked:
        raise StaleStateVersion("Original authorization changed")
    revoked = known.model_copy(update={"revision": known.revision + 1, "revoked": True})
    session_id = str(task["session_id"])
    await repo.save_method_authorization(
        owner, session_id, revoked.model_dump(mode="json"), previous=known.revision
    )
    await repo.append_event(
        session_id=session_id,
        task_id=str(task["id"]),
        kind="task",
        event_type="method/permissionsRevoked",
        payload={
            "call_id": str(known.call_id),
            "revision": revoked.revision,
            "context": context,
            "grants": [g.grant_id for g in known.grants],
            "reason": "owner_permission_revoked",
            "action": scope["action"],
        },
    )
