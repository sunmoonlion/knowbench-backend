"""Withdraw one authorized method path while holding its session and task locks."""

from __future__ import annotations

from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.method_capabilities import (
    resource_request_id,
)
from app.domain.workbench.capabilities import (
    CapabilityError,
)
from app.domain.workbench.states import (
    ATTEMPT_TERMINAL,
    TaskState,
)


async def withdraw_path(
    repo: WorkbenchStore,
    owner: str,
    session_id: str,
    scope: dict[str, Any],
    selected: dict[str, Any],
    paths: dict[str, dict[str, Any]],
    *,
    reason: str,
) -> dict[str, Any]:
    """The task and session are locked. Stop only this authorized invocation."""
    from app.application.workbench.method_calls import root_call
    from app.domain.workbench.method_authorization import MethodAuthorization

    root = await root_call(repo, scope["task"])
    raw = await repo.method_authorization(owner, root["id"], lock=True)
    if raw is None:
        raise CapabilityError("This method has no confirmed permissions")
    old = MethodAuthorization.model_validate(raw)
    context = scope["context"]
    detail = paths.get(context) or {}
    signed = detail.get("authorization") or {}
    if signed.get("call_id") != root["id"] or not signed.get("invocation_id"):
        raise CapabilityError("This path has no confirmed permissions")
    retained = tuple(g for g in old.grants if g.confirmation_context != context)
    other = any(
        key != context
        and (doc.get("authorization") or {}).get("call_id") == root["id"]
        and not doc["authorization"].get("withdrawn")
        for key, doc in paths.items()
    )
    revoked = old.model_copy(
        update={
            "grants": retained,
            "revoked": old.revoked or not (other or retained),
            "revision": old.revision + 1,
        }
    )
    paths[context] = {**detail, "authorization": {**signed, "withdrawn": True}}
    await repo.save_method_authorization(
        owner,
        session_id,
        revoked.model_dump(mode="json"),
        previous=old.revision,
    )
    if signed["invocation_id"] != root["id"]:
        child_raw = await repo.method_authorization(
            owner, signed["invocation_id"], lock=True
        )
        if child_raw:
            child = MethodAuthorization.model_validate(child_raw)
            if str(child.parent_call_id) != root["id"] or any(
                g.confirmation_context != context for g in child.grants
            ):
                raise CapabilityError("Method permission path changed")
            await repo.save_method_authorization(
                owner,
                session_id,
                child.model_copy(
                    update={
                        "revoked": True,
                        "revision": child.revision + 1,
                    }
                ).model_dump(mode="json"),
                previous=child.revision,
            )
    await repo.append_event(
        session_id=session_id,
        task_id=str(scope["task"]["id"]),
        kind="task",
        event_type="method/permissionsRevoked",
        payload={
            "call_id": root["id"],
            "revision": revoked.revision,
            "context": context,
            "invocation_id": signed["invocation_id"],
            "grants": signed["grants"],
            "reason": reason,
        },
    )
    runtime = selected["runtime"]
    if (runtime.get("method") or {}).get("context") == context:
        await repo.capability_runtime(
            owner,
            session_id,
            {**runtime, "aborted": True, "status": "completed"},
        )
    attempt = scope.get("attempt")
    if attempt and attempt["status"] not in ATTEMPT_TERMINAL:
        await repo.update_attempt(
            str(attempt["id"]),
            refs={
                **(attempt.get("refs") or {}),
                "permission_revocation": {
                    "call_id": root["id"],
                    "revision": revoked.revision,
                    "context": scope["context"],
                    "resource_request_id": resource_request_id(scope["task"], scope),
                },
            },
        )
    # A withdrawn permission invalidates an unexecuted action immediately.
    # Keep a running/unknown receipt intact; stopping a turn is separate.
    task = scope["task"]
    if task["state"] == TaskState.WAITING and attempt:
        # All live requests in the revoked method attempt lose their basis,
        # even if the display pointer happened to name its native sibling.
        waits = await repo.task_waits(str(task["id"]))
        if any(
            str(row.get("attempt_id")) == str(attempt["id"])
            and (row.get("capability_call_id") or row.get("request_id"))
            for row in waits
        ):
            await repo.cancel_pending_interactions(
                task_id=str(task["id"]),
                reason=reason,
                attempt_id=str(attempt["id"]),
            )
            await repo.recover_calls(owner, session_id)
    return selected
