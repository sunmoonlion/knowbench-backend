"""Receipt-only actions for a person's existing external-agent account."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from app.domain.workbench.capabilities import (
    CapabilityAuthOutcomeUnknown,
    CapabilityError,
    CapabilityReauthRequired,
    digest,
    external_account,
)
from app.domain.workbench.errors import Forbidden, WorkbenchError
from app.domain.workbench.external_history import (
    EXTERNAL_STATES,
    IN_FLIGHT,
    ReceiptAction,
    matches_submission,
    original_receipt,
)


def page(items, limit, field):
    if len(items) <= limit:
        return None
    return {"at": items[limit - 1][field], "id": items[limit - 1]["id"]}


def operation(action, remote):
    if action == "cancel":
        return "a2a_cancel_task"
    return "a2a_get_task" if remote else "a2a_reconcile_task"


class ExternalHistory:
    def __init__(self, capabilities):
        self.svc = capabilities
        self.repo = capabilities.repo
        self.oauth = capabilities.oauth

    async def accounts(self, owner, status, at, after, limit):
        async with self.repo.transaction():
            rows = await self.repo.external_accounts(
                owner, status, at, after, limit + 1
            )
        return {"accounts": rows[:limit], "next": page(rows, limit, "activity")}

    async def submissions(
        self,
        owner: str,
        connection: str,
        at: datetime | None,
        after: UUID | None,
        limit: int,
    ) -> dict[str, Any]:
        async with self.repo.transaction():
            asset = await self.repo.capability_asset(owner, connection)
            if not external_account(asset):
                raise Forbidden("Expected a historical external account")
            calls = await self.repo.external_submissions(
                owner, connection, at, after, limit + 1
            )
            binding = await self.binding(owner, asset)
            return {
                "submissions": [
                    await self.view(owner, asset, c, binding=binding)
                    for c in calls[:limit]
                ],
                "next": page(calls, limit, "created_at"),
            }

    async def binding(self, owner: str, asset: dict[str, Any]) -> str:
        if asset["status"] != "active":
            return ""
        try:
            creds, _ = await self.oauth.read_credentials(owner, asset)
            return creds["binding"]
        except CapabilityError:
            return ""

    def allowed(self, asset: dict[str, Any], name: str, binding: str) -> bool:
        detail = asset["detail"]
        info = detail["oauth"]
        try:
            provider = self.oauth.provider(info["provider_id"])
            descriptors = [d for d in detail.get("tools", []) if d.get("name") == name]
            if (
                provider.protocol != "a2a"
                or provider.issuer != info["issuer"]
                or provider.service_url != detail["url"]
                or binding != provider.binding()
                or name not in provider.tool_scopes
                or not set(provider.tool_scopes[name]) <= set(info["scopes"])
                or len(descriptors) != 1
            ):
                return False
            self.svc.operations.history_policy(
                provider.service_url, name, digest(descriptors[0])
            )
        except CapabilityError:
            return False
        return True

    async def view(
        self,
        owner: str,
        asset: dict[str, Any],
        call: dict[str, Any],
        *,
        binding: str | None = None,
    ) -> dict[str, Any]:
        if binding is None:
            binding = await self.binding(owner, asset)
        proof = await self.repo.external_evidence(call)
        remote, state = original_receipt(call)
        identifiers = {
            i for i in (remote, proof["remote_id"], *proof["reconciled"]) if i
        }
        conflict = len(identifiers) > 1
        remote = next(iter(identifiers), None) if not conflict else None
        state = proof["remote_state"] or state
        if not isinstance(state, str) or state not in EXTERNAL_STATES or not remote:
            state = None
        canceled = proof["canceled"] or bool(
            remote and await self.repo.legacy_cancellation(call, remote)
        )
        pending = proof["status"] == "checking" and proof["created_at"] > datetime.now(
            UTC
        ) - timedelta(minutes=2)
        available = (
            not pending
            and not conflict
            and asset["status"] == "active"
            and matches_submission(asset, call)
            and (not state or state in IN_FLIGHT)
        )
        visible = False
        project = None
        try:
            session = await self.repo.get_session(
                call["session_id"], owner_actor_id=owner, visible_only=True
            )
            visible = (
                not session.get("archived_at")
                and session.get("origin") != "knowlab-test"
            )
            if call.get("task_id"):
                task = await self.repo.get_task(call["task_id"], owner_actor_id=owner)
                visible = visible and str(task["session_id"]) == call["session_id"]
            if visible:
                project = session.get("project_id")
        except WorkbenchError:
            visible = False
        available = available and visible
        snapshot = digest(
            [
                owner,
                asset["id"],
                asset["revision"],
                call["session_id"],
                call["id"],
                call["digest"],
                call["status"],
                remote,
                state,
                str(proof["id"]),
                proof["status"],
                canceled,
            ]
        )
        return {
            "id": call["id"],
            "project_id": project,
            "work_visible": visible,
            "session_id": call["session_id"],
            "task_id": call.get("task_id"),
            "submitted_at": call["created_at"],
            "original_status": call["status"],
            "remote_id": remote,
            "remote_state": state,
            "cancel_requested": canceled,
            "latest_action": proof["action"],
            "latest_status": "unknown"
            if proof["status"] == "checking" and not pending
            else proof["status"],
            "snapshot": snapshot,
            "can_check": available
            and self.allowed(asset, operation("check", remote), binding),
            "can_cancel": bool(
                available
                and not canceled
                and remote
                and state in IN_FLIGHT
                and proof["status"] in (None, "confirmed")
                and self.allowed(asset, operation("cancel", remote), binding)
            ),
        }

    async def validated(
        self, owner: str, connection: str, call_id: str, body: ReceiptAction
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        initial = await self.repo.capability_call(owner, call_id)
        if (
            initial["session_id"] != str(body.session_id)
            or initial["connection_id"] != connection
        ):
            raise Forbidden("External call does not belong to this work and account")
        await self.svc._locked_call_session(owner, initial)
        call = await self.repo.capability_call(owner, call_id, lock=True)
        asset = await self.repo.capability_asset(owner, connection, lock=True)
        if not external_account(asset) or asset["revision"] != body.revision:
            raise CapabilityError("External account has changed")
        view = await self.view(owner, asset, call)
        if body.snapshot != view["snapshot"] or not view["can_" + body.action]:
            raise CapabilityError(
                "External receipt action unavailable. Reload the original call."
            )
        return asset, view

    async def act(
        self, owner: str, connection: str, call_id: str, body: ReceiptAction
    ) -> dict[str, Any]:
        async with self.repo.transaction():
            asset, view = await self.validated(owner, connection, call_id, body)
        name = operation(body.action, view["remote_id"])
        provider, token, generation = await self.oauth.credential(
            owner, connection, body.revision, name
        )
        try:
            subject, _ = await self.oauth.identity(provider, token)
            if subject != asset["detail"]["oauth"]["account_id"]:
                raise CapabilityReauthRequired("External account changed")
            async with self.repo.transaction():
                current, view = await self.validated(owner, connection, call_id, body)
                check_id = str(uuid4())
                if not await self.repo.credential_matches(
                    owner, current, generation
                ) or not await self.repo.claim_external_check(check_id, call_id, body):
                    raise CapabilityError("External account or receipt changed")
            receipt = None
            try:
                receipt = await self.oauth.transport.check_external_task(
                    provider, token, body.action, call_id, view["remote_id"]
                )
            finally:
                async with self.repo.transaction():
                    await self.repo.finish_external_check(check_id, receipt)
        except (CapabilityReauthRequired, CapabilityAuthOutcomeUnknown):
            await self.oauth.reject(
                owner, connection, body.revision, generation, "provider_rejected_token"
            )
            raise
        async with self.repo.transaction():
            return await self.view(
                owner,
                await self.repo.capability_asset(owner, connection),
                await self.repo.capability_call(owner, call_id),
            )
