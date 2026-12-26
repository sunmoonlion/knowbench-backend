"""External account authorizations scoped to one reviewed service and one asset."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from cryptography.fernet import InvalidToken

from app.application.ports.oauth import (
    AccountTransport,
    Authorization,
    BeforeSend,
    PageRecorder,
    SetupRef,
)
from app.application.ports.workbench import Cipher
from app.application.workbench.call_policy import send_mcp
from app.application.workbench.connection_setup import save_account
from app.application.workbench.mcp_refresh import discover_account
from app.application.workbench.resource_handoffs import require_open
from app.application.workbench.tool_registry import mcp_catalog
from app.domain.workbench.capabilities import (
    CapabilityAuthOutcomeUnknown,
    CapabilityError,
    CapabilityReauthRequired,
    DifferentAccount,
    digest,
    require_open_protocol,
)
from app.domain.workbench.connection_credentials import seal, unseal
from app.domain.workbench.connection_oauth import OAuthProvider, OAuthStart
from app.domain.workbench.connection_setup import ConnectionResult
from app.domain.workbench.errors import StaleStateVersion, WorkbenchError
from app.domain.workbench.mcp_services import McpService

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities, McpPort


class ConnectionOAuth:
    def __init__(
        self,
        service: Capabilities,
        providers: Sequence[OAuthProvider],
        transport: AccountTransport | None,
        remote: McpPort,
        cipher: Cipher | None,
        web_origin: str,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.service = service
        self.repo, self.transport, self.remote, self.cipher = (
            service.repo,
            transport,
            remote,
            cipher,
        )
        self.providers = {p.provider_id: p for p in providers}
        self.urls = {p.service_url for p in providers}
        self.protocols: dict[str, Literal["mcp", "a2a"]] = {
            p.service_url: p.protocol for p in providers
        }
        self.origin = web_origin.rstrip("/")
        self.now = now or (lambda: datetime.now(UTC))

    def provider(self, provider_id: str | None) -> OAuthProvider:
        provider = self.providers.get(provider_id) if provider_id else None
        if provider is None or self.cipher is None:
            raise CapabilityError("This connection provider is unavailable")
        return provider

    def callback(self, provider: OAuthProvider) -> str:
        return f"{self.origin}/api/workbench/capabilities/oauth/{provider.provider_id}/callback"

    def encrypt(self, value: str) -> str:
        if self.cipher is None:
            raise CapabilityError("The connection credential key is unavailable")
        return self.cipher.encrypt(json.dumps(value).encode()).decode()

    def decrypt(self, value: str | None) -> str:
        if self.cipher is None or not value:
            raise CapabilityError("The connection credential key is unavailable")
        try:
            verifier = json.loads(self.cipher.decrypt(value.encode()))
            if not isinstance(verifier, str) or not verifier:
                raise CapabilityError("Authorization verifier unavailable")
            return verifier
        except (InvalidToken, ValueError):
            raise CapabilityError(
                "The connection credential key is unavailable"
            ) from None

    async def read_credentials(
        self, owner: str, asset: dict[str, Any], *, maintenance: bool = False
    ) -> tuple[dict[str, Any], int]:
        stored, version = await self.repo.account_credential(
            owner, asset, maintenance=maintenance
        )
        value = unseal(self.cipher, owner, asset["id"], asset["detail"], stored)
        if not isinstance(value, dict):
            raise CapabilityError("Expected a verified provider credential")
        return value, version

    async def maintenance_credentials(
        self, owner: str, asset: dict[str, Any]
    ) -> dict[str, Any] | None:
        # An unreadable grant must never prevent local withdrawal.
        try:
            creds, _ = await self.read_credentials(owner, asset, maintenance=True)
            return creds
        except CapabilityError:
            return None

    def terms(self, provider_id: str | None) -> dict[str, Any] | None:
        provider = self.providers.get(provider_id) if provider_id else None
        if not provider or provider.protocol != "mcp" or self.cipher is None:
            return None
        required = {
            scope for scopes in provider.tool_scopes.values() for scope in scopes
        }
        return dict(
            provider_id=provider_id,
            scopes=list(provider.scopes),
            required=sorted(required),
            basis_digest=provider.binding(),
        )

    async def _target(
        self,
        owner: str,
        p: OAuthProvider,
        spec: McpService,
        uid: str | UUID | None,
        revision: int | None,
        expected: str | None = None,
    ) -> dict[str, Any] | None:
        if not uid:
            return None
        asset = await self.repo.capability_asset(owner, str(uid), lock=True)
        info = asset["detail"].get("oauth") or {}
        if (
            asset["kind"] != "connection"
            or asset["detail"].get("service_id") != str(spec.service_id)
            or asset["detail"].get("service_revision") != spec.revision
            or info.get("protocol") != p.protocol
            or info.get("provider_id") != p.provider_id
            or info.get("issuer") != p.issuer
            or asset["detail"]["url"] != p.service_url
            or asset["status"] not in ("active", "reauth_required")
            or asset["revision"] != revision
            or not info.get("account_id")
            or expected
            and expected != info["account_id"]
        ):
            raise StaleStateVersion("Check the original account and revision")
        return asset

    async def _close(
        self, owner: str, tx: SetupRef, status: str, *, previous: str = "authorizing"
    ) -> None:
        await self.repo.move_setup(owner, tx.operation_id, status, previous=previous)
        route = (
            "unknown" if status in ("unknown", "external_unconfirmed") else "cancelled"
        )
        await self.repo.advance_handoff(owner, tx.handoff_id, "authorizing", route)

    async def cancel(self, owner: str, op: UUID) -> ConnectionResult:
        async with self.repo.transaction(independent=True):
            row = await self.repo.locked_authorization(owner, operation=op)
            if row.status == "authorizing":
                await self.repo.consume_verifier(owner, op, None)
                await self._close(owner, row, "expired" if row.expired else "cancelled")
            return await self.repo.setup_result(owner, op)

    async def start(self, owner: str, body: OAuthStart) -> dict[str, Any]:
        origin = urlsplit(self.origin)
        if origin.scheme != "https" and not (
            origin.scheme == "http"
            and origin.hostname in ("localhost", "127.0.0.1", "::1")
        ):
            raise CapabilityError("The registered web callback requires HTTPS")
        request = digest(body.model_dump(mode="json"))
        op = body.operation_id
        async with self.repo.transaction(independent=True):
            if await self.repo.prior_setup(owner, op, claim=request):
                raise StaleStateVersion("Check the original authorization result")
            for overdue in await self.repo.overdue_authorizations(owner):
                await self.repo.consume_verifier(owner, overdue.operation_id, None)
                await self._close(owner, overdue, "expired")
            await require_open(self.service, owner, body.handoff_id, "mcp")
            spec = (await self.repo.personal_mcp_services(owner, lock=True)).get(
                body.service_id
            )
            if (
                not spec
                or not spec.provider_id
                or "oauth" not in spec.authentication
                or spec.revision != body.service_revision
            ):
                raise CapabilityError("This service is unavailable or has changed")
            p = self.provider(spec.provider_id)
            require_open_protocol(p.protocol)
            if p.service_url != spec.url or p.binding() != body.basis_digest:
                raise CapabilityError(
                    "Review the current provider and requested scopes"
                )
            asset = await self._target(
                owner, p, spec, body.connection_id, body.revision
            )
            verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
            redirect = self.callback(p)
            await self.repo.begin_setup(
                owner,
                op,
                request,
                spec,
                "oauth",
                body.handoff_id,
                asset,
                asset["name"] if asset else body.name.strip(),
            )
            await self.repo.register_authorization(
                owner, body, p, digest(state), self.encrypt(verifier), redirect
            )
            await self.repo.advance_handoff(
                owner, body.handoff_id, "open", "authorizing"
            )
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        params = {
            "response_type": "code",
            "client_id": p.client_id,
            "redirect_uri": redirect,
            "scope": " ".join(p.scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if p.resource_indicator:
            params["resource"] = p.service_url
        return {"authorization_url": p.authorization_url + "?" + urlencode(params)}

    def tokens(
        self,
        response: dict[str, Any],
        scopes: Sequence[str],
        old_refresh: str | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        access = response.get("access_token")
        refresh = response.get("refresh_token", old_refresh)
        ttl = response.get("expires_in")
        raw_scope = response.get("scope", " ".join(scopes))
        if (
            not isinstance(response.get("token_type"), str)
            or response["token_type"].lower() != "bearer"
            or not isinstance(access, str)
            or not access.isascii()
            or not access.isprintable()
            or any(c.isspace() for c in access)
            or not 1 <= len(access) <= 16384
            or refresh is not None
            and (not isinstance(refresh, str) or not 1 <= len(refresh) <= 16384)
            or type(ttl) is not int
            or not 0 < ttl <= 315360000
            or not isinstance(raw_scope, str)
        ):
            raise CapabilityReauthRequired(
                "Provider returned unsupported token metadata"
            )
        granted = sorted(set(raw_scope.split()))
        if not set(granted) <= set(scopes):
            raise CapabilityReauthRequired("The provider returned an unexpected scope")
        return {
            "access": access,
            "refresh": refresh,
            "expires": (self.now() + timedelta(seconds=ttl)).timestamp(),
        }, granted

    async def identity(self, p: OAuthProvider, token: str) -> tuple[str, str]:
        return await self.account_identity(p, token, p.account_field, p.label_field)

    async def account_identity(
        self,
        p: OAuthProvider | McpService,
        token: str,
        subject_field: str = "sub",
        label_field: str = "name",
    ) -> tuple[str, str]:
        if not self.transport or not p.account_url:
            raise CapabilityError("The account cannot be verified")
        account = await self.transport.account(p, token)
        subject = account.get(subject_field)
        if (
            not isinstance(subject, str)
            or not subject.strip()
            or len(subject) > 512
            or not subject.isprintable()
        ):
            raise CapabilityReauthRequired(
                "The provider account could not be identified"
            )
        label = account.get(label_field)
        display = label.strip()[:100] if isinstance(label, str) else ""
        return (
            subject,
            f"{display} ({subject})" if display and display != subject else subject,
        )

    async def tools(
        self,
        p: OAuthProvider,
        access: str,
        scopes: Sequence[str],
        *,
        record_page: PageRecorder | None = None,
    ) -> list[dict[str, Any]]:
        require_open_protocol(p.protocol)

        def allowed(batch):
            return [
                t
                for t in batch
                if t["name"] in p.tool_scopes
                and set(p.tool_scopes[t["name"]]) <= set(scopes)
            ]

        async def stage(number, batch, cursor):
            if record_page:
                await record_page(number, allowed(batch), cursor)

        tools = await self.remote.discover(
            p.service_url, access, record_page=stage if record_page else None
        )
        return mcp_catalog(
            p.service_url, allowed(tools), protocol=p.protocol
        ).descriptors()

    def _destination(
        self, tx: Authorization, asset_id: str | UUID | None = None
    ) -> str:
        query = {"kind": "mcp"}
        if tx.handoff_id:
            query["handoff"] = str(tx.handoff_id)
        if asset_id:
            query["asset"] = str(asset_id)
        query["operation"] = str(tx.operation_id)
        return f"{self.origin}/{tx.locale}/workbench/methods?" + urlencode(query)

    async def _current(
        self, owner: str, p: OAuthProvider, tx: Authorization
    ) -> tuple[McpService, dict[str, Any] | None]:
        spec = await self.service.require_service(
            owner,
            dict(
                url=p.service_url,
                auth="oauth",
                oauth=dict(provider_id=p.provider_id),
                service_id=tx.service_id,
                service_revision=tx.service_revision,
            ),
            lock=True,
        )
        target = await self._target(
            owner, p, spec, tx.target_id, tx.target_revision, tx.expected_subject
        )
        return spec, target

    async def finish(
        self,
        owner: str,
        provider_id: str,
        state: str,
        issuer: str | None,
        code: str | None,
        denied: bool,
        *,
        provider_failure: bool = False,
    ) -> str:
        if provider_id in self.providers:
            require_open_protocol(self.providers[provider_id].protocol)
        fingerprint = digest([issuer, code, denied])
        async with self.repo.transaction(independent=True):
            tx = await self.repo.locked_authorization(
                owner, state=digest(state), provider=provider_id
            )
            if tx.status != "authorizing":
                if tx.callback_digest != fingerprint and not (
                    tx.callback_digest is None and tx.status in ("cancelled", "expired")
                ):
                    raise CapabilityError("Check the original authorization response")
                return self._destination(tx, tx.connection_id)
            op = tx.operation_id
            await self.repo.consume_verifier(owner, op, fingerprint)
            if tx.expired:
                await self._close(owner, tx, "expired")
                return self._destination(tx)
            try:
                p = self.provider(provider_id)
                require_open_protocol(p.protocol)
                if (
                    issuer is not None
                    and issuer != p.issuer
                    or tx.binding != p.binding()
                    or tx.redirect_uri != self.callback(p)
                    or tx.requested is not None
                    and list(p.scopes) != tx.requested
                ):
                    raise CapabilityError("Review provider settings")
                if denied or not code:
                    await self._close(
                        owner,
                        tx,
                        "unavailable"
                        if provider_failure
                        else "denied"
                        if denied
                        else "rejected",
                    )
                    return self._destination(tx)
                spec, _ = await self._current(owner, p, tx)
                verifier = self.decrypt(tx.verifier)
            except WorkbenchError as error:
                await self._close(
                    owner,
                    tx,
                    "changed"
                    if isinstance(error, StaleStateVersion)
                    else "unavailable",
                )
                return self._destination(tx)
            await self.repo.move_setup(owner, op, "exchanging", previous="authorizing")

        response = creds = saved = attempt = None
        try:
            if self.transport is None:
                raise CapabilityError("Authorization service unavailable")
            response = await self.transport.token(
                p,
                dict(
                    grant_type="authorization_code",
                    code=code,
                    redirect_uri=tx.redirect_uri,
                    code_verifier=verifier,
                ),
            )
            creds, scopes = self.tokens(response, p.scopes)
            async with self.repo.transaction(independent=True):
                await self.repo.record_grant(owner, op, scopes)
                await self.repo.move_setup(owner, op, "granted", previous="exchanging")
            subject, label = await self.identity(p, creds["access"])
            if tx.expected_subject and subject != tx.expected_subject:
                raise DifferentAccount("Use a new connection for a different account")
            detail = {
                **spec.binding(),
                "url": p.service_url,
                "auth": "oauth",
                "tools": [],
                "account_label": label,
                "checked_at": self.now().isoformat(),
                "oauth": dict(
                    provider_id=p.provider_id,
                    protocol=p.protocol,
                    issuer=p.issuer,
                    account_id=subject,
                    scopes=scopes,
                ),
            }
            creds["binding"] = p.binding()
            async with self.repo.transaction(independent=True):
                current, target = await self._current(owner, p, tx)
                if current.fingerprint != spec.fingerprint:
                    raise StaleStateVersion("Service changed during authorization")
                saved, attempt = await save_account(
                    self.service,
                    owner,
                    op,
                    tx.request_digest,
                    spec,
                    target,
                    tx.connection_name,
                    detail,
                    creds,
                    tx.handoff_id,
                    discover=True,
                )
        except Exception as error:
            if response is None and isinstance(error, CapabilityReauthRequired):
                async with self.repo.transaction(independent=True):
                    await self._close(owner, tx, "rejected", previous="exchanging")
                return self._destination(tx)
            destination = await self._reconcile(
                owner,
                p,
                tx,
                creds,
                error,
                saved,
                attempt,
                bool(response and response.get("access_token")),
            )
            if destination is not None:
                return destination
            # Only the callback that saved this exact request can reach its first listing.

        if not saved or attempt is None:
            return self._destination(tx)
        await discover_account(
            self.service, owner, saved, spec, attempt, resume=False, setup=op
        )
        return self._destination(tx, saved["id"])

    async def _reconcile(
        self,
        owner: str,
        p: OAuthProvider,
        tx: Authorization,
        creds: dict[str, Any] | None,
        error: Exception,
        saved: dict[str, Any] | None,
        attempt: UUID | None,
        issued: bool,
    ) -> str | None:
        # Losing the commit acknowledgement must never withdraw a linked grant.
        op = tx.operation_id
        async with self.repo.transaction(independent=True):
            result = await self.repo.locked_authorization(owner, operation=op)
            if (
                saved
                and result.status == "discovering"
                and str(result.connection_id) == saved["id"]
                and result.revision == saved["revision"]
                and str(result.discovery_id) == str(attempt)
            ):
                return None
            if result.connection_id or result.status not in ("granted", "exchanging"):
                return self._destination(tx, result.connection_id)
            mismatch = isinstance(error, DifferentAccount)
            revoke = not tx.target_id or mismatch
            if tx.target_id and not revoke:
                asset = await self.repo.capability_asset(owner, tx.target_id, lock=True)
                revoke = asset["status"] == "disconnected"
            status = (
                "different_account"
                if mismatch
                else "changed"
                if isinstance(error, StaleStateVersion)
                else "external_unconfirmed"
                if issued
                else "unknown"
            )
            await self._close(owner, tx, status, previous=result.status)
            await self.repo.record_revocation(owner, op, "manual")
        if creds and revoke and await self.revoke(p, creds):
            async with self.repo.transaction(independent=True):
                await self.repo.record_revocation(owner, op, "confirmed")
        return self._destination(tx)

    async def invalidate(self, owner: str, asset: dict[str, Any], reason: str) -> None:
        detail = {**asset["detail"], "reauth_reason": reason}
        await self.repo.capability_update(
            owner,
            asset["id"],
            asset["revision"],
            status="reauth_required",
            detail=detail,
        )

    async def credential(
        self, owner: str, asset_id: str, revision: int, tool: str | None = None
    ) -> tuple[OAuthProvider, str, int]:
        # Claim a single rotation durably before network I/O. A later disconnect can win
        # immediately; a restarted worker cannot replay an uncertain rotating token.
        while True:
            expired = False
            async with self.repo.transaction():
                asset = await self.repo.capability_asset(owner, asset_id, lock=True)
                if asset["status"] != "active" or asset["revision"] != revision:
                    raise CapabilityReauthRequired(
                        "The connection or account binding changed"
                    )
                info = asset["detail"]["oauth"]
                p = self.provider(info["provider_id"])
                creds, version = await self.read_credentials(owner, asset)
                if (
                    creds["binding"] != p.binding()
                    or info.get("issuer") != p.issuer
                    or info.get("protocol") != p.protocol
                    or asset["detail"].get("url") != p.service_url
                ):
                    raise CapabilityReauthRequired("The provider configuration changed")
                if tool is not None and (
                    tool not in p.tool_scopes
                    or not set(p.tool_scopes[tool]) <= set(info["scopes"])
                ):
                    raise CapabilityError(
                        "Connection scope does not permit this operation"
                    )
                now = self.now().timestamp()
                if creds["expires"] > now and "refresh_started" not in creds:
                    return p, creds["access"], version
                if not creds["refresh"] or now - creds.get("refresh_started", now) > 60:
                    await self.invalidate(owner, asset, "refresh_unavailable")
                    expired = True
                elif "refresh_started" not in creds:
                    pending = seal(
                        self.cipher,
                        owner,
                        asset_id,
                        asset["detail"],
                        {**creds, "refresh_started": now},
                        ref=asset["credential_ref"],
                    )
                    claim = await self.repo.rotate_account_credential(
                        owner, asset, version, pending
                    )
                    break
            if expired:
                raise CapabilityReauthRequired(
                    "The external account needs authorization"
                )
            await asyncio.sleep(0.1)
        try:
            if self.transport is None:
                raise CapabilityError("Authorization service unavailable")
            response = await self.transport.token(
                p, {"grant_type": "refresh_token", "refresh_token": creds["refresh"]}
            )
            renewed, scopes = self.tokens(response, info["scopes"], creds["refresh"])
            subject, _ = await self.identity(p, renewed["access"])
            if subject != info["account_id"] or scopes != info["scopes"]:
                await self.revoke(p, renewed)
                raise CapabilityReauthRequired("The external account or scopes changed")
            renewed["binding"] = p.binding()
            sealed = seal(
                self.cipher,
                owner,
                asset_id,
                asset["detail"],
                renewed,
                ref=asset["credential_ref"],
            )
        except CapabilityError as exc:
            reason = (
                "grant_invalid"
                if isinstance(exc, CapabilityReauthRequired)
                else "refresh_outcome_unknown"
            )
            await self.reject(owner, asset_id, revision, claim, reason)
            raise
        async with self.repo.transaction():
            current = await self.repo.capability_asset(owner, asset_id, lock=True)
            won = (
                current["status"] == "active"
                and current["revision"] == revision
                and await self.repo.credential_matches(owner, current, claim)
            )
            if won:
                version = await self.repo.rotate_account_credential(
                    owner, current, claim, sealed
                )
        if not won:
            if current["status"] in ("disconnected", "disabled", "reauth_required"):
                await self.revoke(p, renewed)
            raise CapabilityReauthRequired("Connection changed during token renewal")
        return p, renewed["access"], version

    async def reject(
        self, owner: str, asset_id: str, revision: int, expected: int, reason: str
    ) -> None:
        async with self.repo.transaction():
            current = await self.repo.capability_asset(owner, asset_id, lock=True)
            if (
                current["status"] == "active"
                and current["revision"] == revision
                and await self.repo.credential_matches(owner, current, expected)
            ):
                await self.invalidate(owner, current, reason)

    async def revoke(self, p: OAuthProvider, creds: dict[str, Any]) -> bool:
        if self.transport is None:
            return False
        tokens = []
        if creds.get("refresh"):
            tokens.append(("refresh_token", creds["refresh"]))
        if creds["access"] != creds.get("refresh"):
            tokens.append(("access_token", creds["access"]))
        confirmed = True
        for hint, token in tokens:
            try:
                accepted = await self.transport.revoke(p, token, hint)
            except CapabilityError:
                accepted = False
            confirmed = confirmed and accepted
        return confirmed

    async def resume_account(
        self, owner: str, asset: dict[str, Any]
    ) -> tuple[OAuthProvider, str]:
        info = asset["detail"]["oauth"]
        provider = self.provider(info["provider_id"])
        creds = await self.maintenance_credentials(owner, asset)
        if not creds:
            raise CapabilityReauthRequired("Authorize this account again")
        if (
            creds["binding"] != provider.binding()
            or info["issuer"] != provider.issuer
            or info["protocol"] != provider.protocol
            or asset["detail"]["url"] != provider.service_url
            or creds["expires"] <= self.now().timestamp()
            or "refresh_started" in creds
        ):
            raise CapabilityReauthRequired("Authorize this account again")
        subject, _ = await self.identity(provider, creds["access"])
        if subject != info["account_id"]:
            raise CapabilityReauthRequired("Account changed while paused")
        return provider, creds["access"]

    async def revoke_disconnected(
        self, asset: dict[str, Any], creds: dict[str, Any] | None
    ) -> bool:
        # The local fence has already committed. Only this invocation has the old secret.
        p = self.providers.get(asset["detail"]["oauth"]["provider_id"])
        if not p or not creds or not self.cipher:
            return False
        try:
            return (
                p.binding() == creds["binding"]
                and await self.revoke(p, creds)
                and "refresh_started" not in creds
            )
        except CapabilityError:
            return False

    async def call(
        self,
        owner: str,
        connection: dict[str, Any],
        intent: dict[str, Any],
        *,
        call: dict[str, Any] | None = None,
        before_send: BeforeSend | None = None,
    ) -> dict[str, Any]:
        name = intent["tool"]["name"]
        require_open_protocol(
            (connection["detail"].get("oauth") or {}).get("protocol", ""), name
        )
        require_open_protocol(intent.get("execution_kind", ""))
        p, token, generation = await self.credential(
            owner, connection["id"], intent["revision"], name
        )
        try:
            require_open_protocol(p.protocol)
            return await send_mcp(
                self.remote,
                p.service_url,
                token,
                name,
                intent["arguments"],
                before_send=before_send,
            )
        except (CapabilityReauthRequired, CapabilityAuthOutcomeUnknown):
            await self.reject(
                owner,
                connection["id"],
                intent["revision"],
                generation,
                "provider_rejected_token",
            )
            raise
