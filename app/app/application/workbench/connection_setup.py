"""One owner-bound attempt. Repeat submissions never repeat identity or listing requests."""

from datetime import UTC, datetime
from uuid import uuid4

from app.application.workbench import resource_handoffs
from app.application.workbench.mcp_refresh import discover_account
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityReauthRequired,
    DifferentAccount,
    digest,
    public_asset,
)
from app.domain.workbench.connection_credentials import seal
from app.domain.workbench.errors import StaleStateVersion, WorkbenchError


async def _target(svc, owner, target, body):
    asset = await svc.repo.capability_asset(owner, target, lock=True)
    detail = asset["detail"]
    if asset["status"] == "disconnected":
        raise CapabilityError("Use a new connection after disconnecting")
    if asset["status"] == "disabled":
        raise CapabilityError("Resume the account before changing credentials")
    if asset["revision"] != body.revision:
        raise CapabilityError("This connection has changed")
    if (
        asset["kind"] != "connection"
        or detail.get("auth") != "bearer"
        or not detail.get("bearer_subject")
    ):
        raise CapabilityError("The account cannot be verified. Use a new connection")
    spec = await svc.require_service(owner, detail, lock=True)
    if not spec.account_url:
        raise CapabilityError("The account cannot be verified. Use a new connection")
    return spec, asset


async def _replay(svc, owner, result):
    if result.status == "different_account":
        raise DifferentAccount("Use a new connection for a different account")
    if result.status == "rejected":
        raise CapabilityReauthRequired("The provider rejected this credential")
    if result.status in ("connected", "incomplete"):
        asset = await svc.repo.capability_asset(owner, str(result.connection_id))
        if asset["revision"] == result.revision:
            return public_asset(asset)
    raise StaleStateVersion("Check the original connection result")


async def connect(svc, owner, body, *, target=None, handoff=None):
    repo = svc.repo
    op = body.operation_id
    request = digest([str(target), str(handoff), body.model_dump(mode="json")])
    async with repo.transaction(independent=True):
        prior = await repo.prior_setup(owner, op, claim=request)
        if prior:
            return await _replay(svc, owner, prior)
        if body.token and svc.cipher is None:
            raise CapabilityError("Credential storage is unavailable")
        await resource_handoffs.require_open(svc, owner, handoff, "mcp")
        if target:
            spec, asset = await _target(svc, owner, target, body)
            auth = "bearer"
        else:
            directory = await repo.personal_mcp_services(owner, lock=True)
            spec = directory.get(body.service_id)
            asset = None
            auth = body.auth
            if (
                not spec
                or spec.revision != body.service_revision
                or auth not in spec.authentication
            ):
                raise CapabilityError(
                    "This service or authentication type is unavailable"
                )
            if not body.name.strip() or (
                not (spec.account_url and body.token)
                and not (body.account_label or "").strip()
            ):
                raise CapabilityError(
                    "Supply a name and an account label for unverified connections"
                )
        await repo.begin_setup(
            owner,
            op,
            request,
            spec,
            auth,
            handoff,
            asset,
            asset["name"] if asset else body.name.strip(),
        )

    try:
        identity = await svc.bearer_identity(
            spec,
            body.token,
            expected=asset["detail"]["bearer_subject"] if asset else None,
        )
        # Without a verified subject, a complete authorized listing is the only
        # evidence of access. Never persist a token for a failed unverified attempt.
        tools = [] if identity else await svc._discover(owner, spec.url, body.token)
        detail = {
            **spec.binding(),
            "url": spec.url,
            "auth": auth,
            "account_label": identity["account_label"]
            if identity
            else body.account_label.strip(),
            **identity,
            "tools": tools,
            "checked_at": datetime.now(UTC).isoformat(),
        }
        uid = target or str(uuid4())
        credential = (
            seal(svc.cipher, owner, uid, detail, body.token) if body.token else None
        )
        async with repo.transaction(independent=True):
            await resource_handoffs.require_open(svc, owner, handoff, "mcp")
            if asset is not None:
                current, fresh = await _target(svc, owner, target, body)
                if fresh["credential_ref"] != asset["credential_ref"]:
                    raise StaleStateVersion("The account credential changed")
            else:
                current = await svc.require_service(owner, detail, lock=True)
            if current.fingerprint != spec.fingerprint:
                raise StaleStateVersion("The service changed during verification")
            if target:
                saved = await repo.capability_update(
                    owner,
                    uid,
                    body.revision,
                    status="active",
                    detail=detail,
                    credential=credential,
                )
                await repo.clear_connection_defaults(owner, saved, "renewed")
            else:
                saved = await repo.capability_insert(
                    dict(
                        id=uid,
                        owner_actor_id=owner,
                        kind="connection",
                        name=body.name.strip(),
                        status="active",
                        request_id="mcp:" + str(op),
                        request_digest=request,
                        detail=detail,
                    ),
                    credential=credential,
                )
            attempt = (
                await repo.open_refresh(owner, saved, spec, None) if identity else None
            )
            await repo.move_setup(
                owner,
                op,
                "discovering" if attempt else "connected",
                saved=saved,
                discovery=attempt,
            )
            await repo.advance_handoff(owner, handoff, "open", "completed", saved)
    except WorkbenchError as exc:
        status = (
            "different_account"
            if isinstance(exc, DifferentAccount)
            else "rejected"
            if isinstance(exc, CapabilityReauthRequired)
            else "changed"
            if isinstance(exc, StaleStateVersion)
            else "unavailable"
        )
        async with repo.transaction(independent=True):
            await repo.move_setup(owner, op, status)
        raise
    if attempt:
        await discover_account(svc, owner, saved, spec, attempt, resume=False, setup=op)
        return await _replay(svc, owner, await repo.setup_result(owner, op))
    return public_asset(saved)
