"""External account authorizations scoped to one reviewed service and one asset."""

import asyncio
import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from cryptography.fernet import InvalidToken

from app.application.workbench.call_policy import send_mcp
from app.application.workbench.tool_registry import mcp_catalog
from app.domain.workbench.capabilities import (
    CapabilityAuthOutcomeUnknown,
    CapabilityError,
    CapabilityReauthRequired,
    digest,
    external_account,
    public_asset,
    require_open_protocol,
)


class ConnectionOAuth:
    def __init__(
        self, service, providers, transport, remote, cipher, web_origin, *, now=None
    ):
        self.service = service
        self.repo, self.transport, self.remote, self.cipher = (
            service.repo,
            transport,
            remote,
            cipher,
        )
        self.providers = {p.provider_id: p for p in providers}
        self.urls = {p.service_url for p in providers}
        self.protocols = {p.service_url: p.protocol for p in providers}
        self.origin = web_origin.rstrip("/")
        self.now = now or (lambda: datetime.now(UTC))

    def provider(self, provider_id):
        provider = self.providers.get(provider_id)
        if provider is None or self.cipher is None:
            raise CapabilityError("This connection provider is unavailable")
        return provider

    def callback(self, provider):
        return f"{self.origin}/api/workbench/capabilities/oauth/{provider.provider_id}/callback"

    def encrypt(self, value):
        return self.cipher.encrypt(json.dumps(value).encode()).decode()

    def decrypt(self, value):
        try:
            return json.loads(self.cipher.decrypt(value.encode()))
        except InvalidToken:
            raise CapabilityError(
                "The connection credential key is unavailable"
            ) from None

    def same_credential(self, current, expected):
        # A maintenance re-encryption preserves the credential and any refresh claim.
        return current == expected or bool(
            current and expected and self.decrypt(current) == self.decrypt(expected)
        )

    async def start(self, owner, body):
        spec = (await self.repo.personal_mcp_services(owner)).get(body.service_id)
        if not spec or not spec.provider_id or spec.revision != body.service_revision:
            raise CapabilityError("This service is unavailable or has changed")
        p = self.provider(spec.provider_id)
        require_open_protocol(p.protocol)
        if p.service_url != spec.url:
            raise CapabilityError("The provider configuration changed")
        verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        origin = urlsplit(self.origin)
        if origin.scheme != "https" and not (
            origin.scheme == "http"
            and origin.hostname in ("localhost", "127.0.0.1", "::1")
        ):
            raise CapabilityError("The registered web callback requires HTTPS")
        redirect = self.callback(p)
        context = {
            **body.model_dump(mode="json"),
            "binding": p.binding(),
            "redirect": redirect,
        }
        async with self.repo.transaction():
            if body.handoff_id:
                from app.application.workbench.resource_handoffs import require_open

                await require_open(self.service, owner, body.handoff_id, "mcp")
                await self.repo.advance_handoff(
                    owner, body.handoff_id, "open", "authorizing"
                )
            if body.connection_id:
                asset = await self.repo.capability_asset(
                    owner, str(body.connection_id), lock=True
                )
                info = asset["detail"].get("oauth") or {}
                if (
                    asset["detail"].get("service_id") != str(body.service_id)
                    or asset["detail"].get("service_revision") != body.service_revision
                    or info.get("protocol") != p.protocol
                    or info.get("provider_id") != p.provider_id
                    or info.get("issuer") != p.issuer
                    or asset["detail"]["url"] != p.service_url
                    or asset["status"] == "disconnected"
                    or asset["revision"] != body.revision
                ):
                    raise CapabilityError("The connection has changed")
            await self._service(owner, p, context, lock=True)
            await self.repo.start_connection_oauth(
                owner,
                p.provider_id,
                digest(state),
                self.encrypt(verifier),
                context,
                self.now() + timedelta(minutes=10),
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

    def tokens(self, response, scopes, old_refresh=None):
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

    async def identity(self, p, token):
        account = await self.transport.account(p, token)
        subject = account.get(p.account_field)
        if (
            not isinstance(subject, str)
            or not subject.strip()
            or len(subject) > 512
            or not subject.isprintable()
        ):
            raise CapabilityReauthRequired(
                "The provider account could not be identified"
            )
        label = account.get(p.label_field)
        display = label.strip()[:100] if isinstance(label, str) else ""
        return (
            subject,
            f"{display} ({subject})" if display and display != subject else subject,
        )

    async def tools(self, p, access, scopes):
        require_open_protocol(p.protocol)
        tools = await self.remote.discover(p.service_url, access)
        return mcp_catalog(
            p.service_url,
            [
                t
                for t in tools
                if t["name"] in p.tool_scopes
                and set(p.tool_scopes[t["name"]]) <= set(scopes)
            ],
            protocol=p.protocol,
        ).descriptors()

    def _destination(self, ctx, status, asset_id=None):
        query = {"kind": "mcp"}
        if ctx.get("handoff_id"):
            query["handoff"] = str(ctx["handoff_id"])
        if asset_id:
            query["asset"] = str(asset_id)
        if status != "completed":
            query["authorization"] = "incomplete" if status == "cancelled" else "check"
        return f"{self.origin}/{ctx['locale']}/workbench/methods?" + urlencode(query)

    async def finish(self, owner, provider_id, state, issuer, code, denied):
        p = self.provider(provider_id)
        require_open_protocol(p.protocol)
        state_hash = digest(state)
        fingerprint = digest([issuer, code, denied])
        async with self.repo.transaction():
            tx = await self.repo.consume_connection_oauth(
                owner, provider_id, state_hash
            )
            if tx is None:
                receipt = await self.repo.oauth_receipt(
                    owner, provider_id, state_hash, fingerprint
                )
                if not receipt:
                    raise CapabilityError(
                        "The authorization has expired or was already used"
                    )
                return self._destination(
                    receipt, receipt["status"], receipt["asset_id"]
                )
            ctx = tx["context"]
            await self.repo.claim_oauth_callback(
                owner, provider_id, state_hash, ctx, fingerprint
            )
        try:
            if (
                issuer is not None
                and issuer != p.issuer
                or p.binding() != ctx["binding"]
                or self.callback(p) != ctx["redirect"]
            ):
                raise CapabilityError("The authorization did not complete")
            if denied:
                async with self.repo.transaction():
                    await self.repo.record_oauth_result(owner, state_hash, "cancelled")
                return self._destination(ctx, "cancelled")
            if not code:
                raise CapabilityError("The authorization did not complete")
            return await self._exchange(owner, p, state, code, tx)
        except Exception:
            async with self.repo.transaction():
                await self.repo.record_oauth_result(owner, state_hash, "unknown")
            raise

    async def _service(self, owner, p, ctx, *, lock=False):
        return await self.service.require_service(
            owner,
            dict(
                url=p.service_url,
                auth="oauth",
                oauth=dict(provider_id=p.provider_id),
                service_id=ctx.get("service_id"),
                service_revision=ctx.get("service_revision"),
            ),
            lock=lock,
        )

    async def _exchange(self, owner, p, state, code, tx):
        ctx = tx["context"]
        spec = await self._service(owner, p, ctx)
        if ctx["connection_id"]:
            async with self.repo.transaction():
                target = await self.repo.capability_asset(owner, ctx["connection_id"])
                if (
                    external_account(target)
                    or target["revision"] != ctx["revision"]
                    or target["status"] == "disconnected"
                ):
                    raise CapabilityError("The connection changed before authorization")
        response = await self.transport.token(
            p,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": ctx["redirect"],
                "code_verifier": self.decrypt(tx["verifier"]),
            },
        )
        creds, scopes = self.tokens(response, p.scopes)
        try:
            subject, label = await self.identity(p, creds["access"])
            if (
                ctx["connection_id"]
                and target["detail"]["oauth"]["account_id"] != subject
            ):
                await self.revoke(p, creds)
                raise CapabilityError("Use a new connection for a different account")
            descriptors = await self.tools(p, creds["access"], scopes)
        except Exception:
            if not ctx["connection_id"]:
                await self.revoke(p, creds)
            raise
        detail = {
            **spec.binding(),
            "url": p.service_url,
            "account_label": label,
            "auth": "oauth",
            "tools": descriptors,
            "checked_at": self.now().isoformat(),
            "oauth": {
                "provider_id": p.provider_id,
                "protocol": p.protocol,
                "issuer": p.issuer,
                "account_id": subject,
                "scopes": scopes,
            },
        }
        creds["binding"] = p.binding()
        asset_id = ctx["connection_id"] or str(uuid4())
        changed = False
        saved = None
        try:
            async with self.repo.transaction():
                await self._service(owner, p, ctx, lock=True)
                if ctx["connection_id"]:
                    asset = await self.repo.capability_asset(
                        owner, ctx["connection_id"], lock=True
                    )
                    changed = (
                        asset["revision"] != ctx["revision"]
                        or asset["status"] == "disconnected"
                    )
                    if not changed:
                        saved = await self.repo.capability_update(
                            owner,
                            asset["id"],
                            asset["revision"],
                            status="active",
                            detail=detail,
                            secret=self.encrypt(creds),
                        )
                else:
                    saved = await self.repo.capability_insert(
                        {
                            "id": asset_id,
                            "owner_actor_id": owner,
                            "kind": "connection",
                            "name": ctx["name"],
                            "status": "active",
                            "detail": detail,
                            "secret": self.encrypt(creds),
                            "request_id": "oauth:" + digest(state),
                            "request_digest": digest(ctx),
                        }
                    )
                if saved is not None:
                    await self.repo.record_oauth_result(
                        owner, digest(state), "completed", saved
                    )
        except Exception:
            if not ctx["connection_id"]:
                from app.domain.workbench.errors import NotFound

                # A lost commit acknowledgement may leave a usable connection.
                try:
                    async with self.repo.transaction():
                        await self.repo.capability_asset(owner, asset_id)
                except NotFound:
                    await self.revoke(p, creds)
            raise
        if ctx["connection_id"] and changed:
            if asset["status"] == "disconnected":
                await self.revoke(p, creds)
            raise CapabilityError("The connection changed during authorization")
        return self._destination(ctx, "completed", asset_id)

    async def invalidate(self, owner, asset, reason):
        detail = {**asset["detail"], "reauth_reason": reason}
        await self.repo.capability_update(
            owner,
            asset["id"],
            asset["revision"],
            status="reauth_required",
            detail=detail,
            secret=None,
        )

    async def credential(self, owner, asset_id, revision, tool=None):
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
                creds = self.decrypt(asset["secret"])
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
                    return p, creds["access"], asset["secret"]
                if not creds["refresh"] or now - creds.get("refresh_started", now) > 60:
                    await self.invalidate(owner, asset, "refresh_unavailable")
                    expired = True
                elif "refresh_started" not in creds:
                    claim = self.encrypt({**creds, "refresh_started": now})
                    await self.repo.rotate_connection_secret(
                        owner, asset_id, revision, claim
                    )
                    break
            if expired:
                raise CapabilityReauthRequired(
                    "The external account needs authorization"
                )
            await asyncio.sleep(0.1)
        try:
            response = await self.transport.token(
                p, {"grant_type": "refresh_token", "refresh_token": creds["refresh"]}
            )
            renewed, scopes = self.tokens(response, info["scopes"], creds["refresh"])
            subject, _ = await self.identity(p, renewed["access"])
            if subject != info["account_id"] or scopes != info["scopes"]:
                await self.revoke(p, renewed)
                raise CapabilityReauthRequired("The external account or scopes changed")
            renewed["binding"] = p.binding()
            sealed = self.encrypt(renewed)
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
                and self.same_credential(current["secret"], claim)
            )
            if won:
                await self.repo.rotate_connection_secret(
                    owner, asset_id, revision, sealed
                )
        if not won:
            if current["status"] in ("disconnected", "disabled", "reauth_required"):
                await self.revoke(p, renewed)
            raise CapabilityReauthRequired("Connection changed during token renewal")
        return p, renewed["access"], sealed

    async def reject(self, owner, asset_id, revision, expected, reason):
        async with self.repo.transaction():
            current = await self.repo.capability_asset(owner, asset_id, lock=True)
            if (
                current["status"] == "active"
                and current["revision"] == revision
                and self.same_credential(current["secret"], expected)
            ):
                await self.invalidate(owner, current, reason)

    async def revoke(self, p, creds):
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

    async def disconnect(self, owner, asset_id, revision):
        async with self.repo.transaction():
            asset = await self.repo.capability_asset(owner, asset_id, lock=True)
            if asset["status"] == "disconnected":
                return public_asset(asset)
            detail = {
                **asset["detail"],
                "revocation": "local_access_removed; external_revocation_unconfirmed",
            }
            saved = await self.repo.capability_update(
                owner,
                asset_id,
                revision,
                status="disconnected",
                detail=detail,
                secret=None,
            )
        # No further use is allowed even when the provider is unreachable.
        p = self.providers.get(detail["oauth"]["provider_id"])
        if p and asset["secret"] and self.cipher:
            try:
                creds = self.decrypt(asset["secret"])
            except CapabilityError:
                return public_asset(saved)
            if (
                p.binding() == creds["binding"]
                and await self.revoke(p, creds)
                and "refresh_started" not in creds
            ):
                async with self.repo.transaction():
                    detail["revocation"] = "provider_revoked"
                    saved = await self.repo.capability_update(
                        owner,
                        asset_id,
                        saved["revision"],
                        status="disconnected",
                        detail=detail,
                        secret=None,
                    )
        return public_asset(saved)

    async def action(self, owner, asset, body):
        asset_id = asset["id"]
        if body.action == "disconnect":
            return await self.disconnect(owner, asset_id, body.revision)
        if external_account(asset) and body.action != "disable":
            require_open_protocol("a2a")
        if body.action == "refresh":
            p, token, sealed = await self.credential(owner, asset_id, body.revision)
            try:
                tools = await self.tools(p, token, asset["detail"]["oauth"]["scopes"])
            except CapabilityReauthRequired:
                await self.reject(
                    owner, asset_id, body.revision, sealed, "provider_rejected_token"
                )
                raise
        async with self.repo.transaction():
            current = await self.repo.capability_asset(owner, asset_id, lock=True)
            detail = dict(current["detail"])
            if detail.get("service_unavailable") and body.action != "disable":
                raise CapabilityError("This service is unavailable or has changed")
            detail.pop("service_unavailable", None)
            secret = current["secret"]
            if body.action == "refresh" and current["status"] == "active":
                detail.update(tools=tools, checked_at=self.now().isoformat())
                status = "active"
            elif body.action == "disable" and current["status"] == "active":
                if secret and "refresh_started" in self.decrypt(secret):
                    secret = None
                    detail["reauth_reason"] = "refresh_interrupted"
                    status = "reauth_required"
                else:
                    status = "disabled"
            elif body.action == "enable" and current["status"] == "disabled" and secret:
                status = "active"
            else:
                raise CapabilityError("The connection needs a new authorization")
            return public_asset(
                await self.repo.capability_update(
                    owner,
                    asset_id,
                    body.revision,
                    status=status,
                    detail=detail,
                    secret=secret,
                )
            )

    async def call(self, owner, connection, intent, *, call=None, before_send=None):
        name = intent["tool"]["name"]
        require_open_protocol(
            (connection["detail"].get("oauth") or {}).get("protocol", ""), name
        )
        require_open_protocol(intent.get("execution_kind", ""))
        p, token, sealed = await self.credential(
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
                sealed,
                "provider_rejected_token",
            )
            raise
