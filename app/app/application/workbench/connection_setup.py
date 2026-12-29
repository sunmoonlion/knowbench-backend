"""One owner-bound attempt. Repeat submissions never repeat identity or listing requests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from app.application.workbench import resource_handoffs
from app.application.workbench.mcp_refresh import discover_account
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityReauthRequired,
    ConnectionCreate,
    ConnectionRenew,
    DifferentAccount,
    digest,
    public_asset,
)
from app.domain.workbench.connection_credentials import seal
from app.domain.workbench.connection_setup import ConnectionResult
from app.domain.workbench.errors import StaleStateVersion, WorkbenchError
from app.domain.workbench.mcp_services import McpService

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def _target(
    svc: Capabilities, owner: str, target: str, revision: int
) -> tuple[McpService, dict[str, Any]]:
    asset = await svc.repo.capability_asset(owner, target, lock=True)
    detail = asset["detail"]
    if asset["status"] == "disconnected":
        raise CapabilityError("Use a new connection after disconnecting")
    if asset["status"] == "disabled":
        raise CapabilityError("Resume the account before changing credentials")
    if asset["revision"] != revision:
        raise CapabilityError("This connection has changed")
    if (
        asset["kind"] != "connection"
        or detail.get("auth") != "bearer"
        or not detail.get("bearer_subject")
    ):
        raise CapabilityError("The account cannot be verified. Use a new connection")
    spec = await svc.library.require_service(owner, detail, lock=True)
    if not spec.account_url:
        raise CapabilityError("The account cannot be verified. Use a new connection")
    return spec, asset


async def _replay(
    svc: Capabilities, owner: str, result: ConnectionResult
) -> dict[str, Any]:
    if result.status == "different_account":
        raise DifferentAccount("Use a new connection for a different account")
    if result.status == "rejected":
        raise CapabilityReauthRequired("The provider rejected this credential")
    if result.status in ("connected", "incomplete"):
        asset = await svc.repo.capability_asset(owner, str(result.connection_id))
        if asset["revision"] == result.revision:
            return public_asset(asset)
    raise StaleStateVersion("Check the original connection result")


async def connect(
    svc: Capabilities,
    owner: str,
    body: ConnectionCreate | ConnectionRenew,
    *,
    target: str | None = None,
    handoff: UUID | None = None,
) -> dict[str, Any]:
    repo = svc.repo
    op = body.operation_id
    selected = body.target if isinstance(body, ConnectionCreate) else None
    paired = (
        selected.model_dump(mode="json")
        if selected and selected.location != "cloud_browser"
        else None
    )
    request = digest([str(target), str(handoff), body.model_dump(mode="json")])
    async with repo.transaction(independent=True):
        prior = await repo.prior_setup(owner, op, claim=request)
        if prior:
            return await _replay(svc, owner, prior)
        if body.token and svc.cipher is None:
            raise CapabilityError("Credential storage is unavailable")
        await resource_handoffs.require_open(svc, owner, handoff, "mcp")
        if isinstance(body, ConnectionRenew):
            if not target:
                raise CapabilityError("Choose the original connection to renew")
            spec, asset = await _target(svc, owner, target, body.revision)
            auth = "bearer"
            name = asset["name"]
            account_label = ""
        else:
            if target is not None:
                raise CapabilityError("Use renewal to change an existing connection")
            name = body.name.strip()
            account_label = (body.account_label or "").strip()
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
            if (
                bool(spec.locations) != bool(selected)
                or selected
                and selected.location not in spec.locations
            ):
                raise CapabilityError("Choose an explicit reviewed execution location")
            if paired:
                from pydantic import TypeAdapter, ValidationError

                from app.domain.workbench.link_operations import Caption

                try:
                    TypeAdapter(Caption).validate_python(body.account_label)
                except ValidationError as exc:
                    raise CapabilityError(
                        "Use the visible account marker, never a secret"
                    ) from exc
            anonymous = bool(spec.locations and not paired)
            if anonymous and body.account_label is not None:
                raise CapabilityError(
                    "An anonymous browser cannot select a user account"
                )
            if not name or (
                not anonymous
                and not (spec.account_url and body.token)
                and not account_label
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
            name,
        )

    try:
        identity = await svc.library.bearer_identity(
            spec,
            body.token,
            expected=asset["detail"]["bearer_subject"] if asset else None,
        )
        # Without a verified subject, a complete authorized listing is the only
        # evidence of access. Never persist a token for a failed unverified attempt.
        tools = (
            []
            if identity
            else await svc.library.discover(owner, spec.url, body.token, paired=paired)
        )
        detail = {
            **spec.binding(),
            "url": spec.url,
            "auth": auth,
            "account_label": identity["account_label"]
            if identity
            else "anonymous"
            if spec.locations and not paired
            else account_label,
            **({"paired": paired} if paired else {}),
            **identity,
            "tools": tools,
            "checked_at": datetime.now(UTC).isoformat(),
        }
        async with repo.transaction(independent=True):
            await resource_handoffs.require_open(svc, owner, handoff, "mcp")
            if asset is not None:
                current, fresh = await _target(
                    svc, owner, asset["id"], asset["revision"]
                )
                if fresh["credential_ref"] != asset["credential_ref"]:
                    raise StaleStateVersion("The account credential changed")
            else:
                current = await svc.library.require_service(owner, detail, lock=True)
            if current.fingerprint != spec.fingerprint:
                raise StaleStateVersion("The service changed during verification")
            saved, attempt = await save_account(
                svc,
                owner,
                op,
                request,
                spec,
                asset,
                name,
                detail,
                body.token,
                handoff,
                discover=bool(identity),
            )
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


async def save_account(
    svc: Capabilities,
    owner: str,
    op: UUID,
    request: str,
    spec: McpService,
    target: dict[str, Any] | None,
    name: str,
    detail: dict[str, Any],
    secret: str | dict[str, Any] | None,
    handoff: UUID | None,
    *,
    discover: bool,
) -> tuple[dict[str, Any], UUID | None]:
    """Persist the checked identity, key reference, listing request and owner receipt together."""
    repo = svc.repo
    uid = target["id"] if target else str(uuid4())
    credential = seal(svc.cipher, owner, uid, detail, secret) if secret else None
    if target:
        saved = await repo.capability_update(
            owner,
            uid,
            target["revision"],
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
                name=name,
                status="active",
                request_id="mcp:" + str(op),
                request_digest=request,
                detail=detail,
            ),
            credential=credential,
        )
    if not discover:
        await repo.retain_account_contracts(spec, detail["tools"])
    attempt = await repo.open_refresh(owner, saved, spec, None) if discover else None
    oauth = detail["auth"] == "oauth"
    await repo.move_setup(
        owner,
        op,
        "discovering" if attempt else "connected",
        saved=saved,
        discovery=attempt,
        previous="granted" if oauth else "checking",
    )
    await repo.advance_handoff(
        owner, handoff, "authorizing" if oauth else "open", "completed", saved
    )
    return saved, attempt
