"""Exercise account-bound OAuth from the HTTP callback to approved tool dispatch."""

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Literal
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
import mcp_services_fixture as mcp_fixture
import pytest
from connection_change_fixture import confirm
from selection_fixture import selected_proofs
from sqlalchemy import text
from test_capabilities_db import CIPHER, OPERATION, TOOLS, URL, Remote, approval, body
from test_capability_routes_db import application, principal
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from tool_invocation_support import request_call

from app.application.workbench.capabilities import Capabilities
from app.application.workbench.external_history import ExternalHistory
from app.domain.workbench.capabilities import (
    CapabilityError,
    CapabilityReauthRequired,
    SelectionPut,
    digest,
    tool_key,
)
from app.domain.workbench.connection_oauth import OAuthProvider, OAuthStart
from app.domain.workbench.external_history import ReceiptAction
from app.infrastructure.workbench import connection_oauth as adapter
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes
from app.interfaces.http.middleware.auth import get_web_current_user

A2A = "https://agent.example.test/rpc"
ORIGIN = "https://bench.example.test"
BASE = "/api/workbench/capabilities"
CENTER = "/api/workbench/method-skill-center"
AUTH = CENTER + "/authorizations"
# Pre-closure descriptors. Test data only.
A2A_TASK = {
    "name": "a2a_get_task",
    "description": "Read the status of a specified external A2A task",
    "inputSchema": {
        "type": "object",
        "properties": {"id": {"type": "string", "minLength": 1, "maxLength": 512}},
        "required": ["id"],
        "additionalProperties": False,
    },
}


def _a2a_tool(name, description, field, schema):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {field: schema},
            "required": [field],
            "additionalProperties": False,
        },
    }


A2A_TOOLS = {
    tool["name"]: tool
    for tool in (
        A2A_TASK,
        _a2a_tool(
            "a2a_submit_task",
            "Submit one text task to the connected A2A service",
            "text",
            {"type": "string", "minLength": 1, "maxLength": 16384},
        ),
        _a2a_tool(
            "a2a_cancel_task",
            "Request cancellation of the specified external A2A task",
            "id",
            A2A_TASK["inputSchema"]["properties"]["id"],
        ),
        _a2a_tool(
            "a2a_reconcile_task",
            "Look up the external task for an uncertain submission in this session",
            "call_id",
            {
                "type": "string",
                "pattern": "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$",
            },
        ),
    )
}


AGENT_OP = OPERATION.model_copy(
    update={
        "service_url": A2A,
        "tool_name": A2A_TASK["name"],
        "effect": "read",
        "operation": "read",
        "descriptor_digest": digest(A2A_TASK),
        "resources": (),
    }
)


class Provider:
    def __init__(self, db, monkeypatch):
        mcp_fixture.directory(monkeypatch, mcp_fixture.service(URL, oauth=True))
        self.db = db
        self.remote = Remote()
        self.now = datetime.now(UTC)
        self.account = "external-one"
        self.grants = []
        self.revoked = []
        self.tasks = []
        self.context = None
        self.operations = (OPERATION, AGENT_OP)
        self.requests = {}
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()
        self.deny_refresh = self.deny_call = False
        self.scopes = "use"
        self.issue_refresh = True
        self.providers = []
        profiles: list[tuple[Literal["a2a", "mcp"], str, str]] = [
            ("a2a", A2A, A2A_TASK["name"]),
            ("mcp", URL, TOOLS[0]["name"]),
        ]
        for protocol, url, name in profiles:
            self.providers.append(
                OAuthProvider(
                    provider_id=protocol,
                    protocol=protocol,
                    service_url=url,
                    issuer="https://issuer.example.test",
                    authorization_url="https://issuer.example.test/authorize",
                    token_url="https://issuer.example.test/token",
                    revocation_url="https://issuer.example.test/revoke",
                    account_url=url.rsplit("/", 1)[0] + "/me",
                    client_id="app",
                    scopes=("use",),
                    tool_scopes={name: ("use",)},
                )
            )

        async def address(url):
            return "192.0.2.1", urlsplit(url).hostname

        monkeypatch.setattr(adapter, "public_address", address)
        self.transport = adapter.OAuthTransport(
            transport=httpx.MockTransport(self.respond)
        )

    async def respond(self, req):
        assert req.url.host == "192.0.2.1"
        assert req.headers["host"] == req.extensions["sni_hostname"]
        if req.url.path == "/token":
            fields = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            self.grants.append(fields["grant_type"])
            assert fields["resource"] in (URL, A2A) and fields["client_id"] == "app"
            if fields["grant_type"] == "authorization_code":
                challenge, redirect = self.requests.pop(fields["code"])
                assert fields["redirect_uri"] == redirect
                assert (
                    base64.urlsafe_b64encode(
                        hashlib.sha256(fields["code_verifier"].encode()).digest()
                    )
                    .decode()
                    .rstrip("=")
                    == challenge
                )
            else:
                self.started.set()
                await self.resume.wait()
                if self.deny_refresh:
                    return httpx.Response(400, json={"error": "invalid_grant"})
            number = len(self.grants)
            return httpx.Response(
                200,
                json={
                    "access_token": f"test-access-{number}",
                    "expires_in": 60,
                    "token_type": "Bearer",
                    "scope": self.scopes,
                    **(
                        {"refresh_token": f"test-refresh-{number}"}
                        if self.issue_refresh
                        else {}
                    ),
                },
            )
        if req.url.path == "/revoke":
            self.revoked.append(parse_qs(req.content.decode())["token"][0])
            return httpx.Response(200)
        assert req.headers["authorization"].startswith("Bearer test-access-")
        if req.url.path == "/me":
            return httpx.Response(
                200, json={"sub": self.account, "name": "Same display name"}
            )
        call = json.loads(req.content)
        assert call["method"] == "GetTask" and call["params"]["historyLength"] == 0
        self.tasks.append(call["params"]["id"])
        if self.deny_call:
            return httpx.Response(401)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": call["id"],
                "result": {
                    "id": call["params"]["id"],
                    "status": {"state": "TASK_STATE_COMPLETED"},
                    "artifacts": ["private"],
                    "contextId": self.context,
                },
            },
        )

    def service(self, session):
        svc = Capabilities(
            WorkbenchRepository(session),
            self.remote,
            CIPHER,
            oauth_providers=self.providers,
            oauth_transport=self.transport,
            web_origin=ORIGIN,
            runtime_url="http://test/api/mcp/capabilities",
            operations=self.operations,
        )
        svc.oauth.now = lambda: self.now
        return svc

    def request(self) -> dict:
        return dict(
            **mcp_fixture.service(URL, oauth=True).binding(),
            operation_id=str(uuid4()),
            basis_digest=self.providers[1].binding(),
        )

    def grant(self, start):
        query = parse_qs(urlsplit(start["authorization_url"]).query)
        assert query["code_challenge_method"] == ["S256"]
        state = query["state"][0]
        self.requests[state] = (query["code_challenge"][0], query["redirect_uri"][0])
        return state

    async def connect(self, protocol="mcp", asset=None):
        async with self.db() as s:
            svc = self.service(s)
            target = (
                {"connection_id": asset["id"], "revision": asset["revision"]}
                if asset
                else {}
            )
            state = self.grant(
                await svc.oauth.start(
                    OWNER, OAuthStart(**self.request(), name="Account", **target)
                )
            )
            await svc.oauth.finish(OWNER, protocol, state, None, state, False)
            assets = await svc.repo.capability_assets(OWNER)
            return next(
                a
                for a in assets
                if a["detail"]["oauth"]["account_id"] == self.account
                and a["detail"]["oauth"]["protocol"] == protocol
            )

    async def lease(self, asset):
        async with self.db() as s:
            return await self.service(s).oauth.credential(
                OWNER, asset["id"], asset["revision"]
            )

    def expire(self):
        self.now += timedelta(seconds=61)


async def test_callback_ownership_expiry_pkce_replay_and_account_switch(
    db, monkeypatch
):
    provider = Provider(db, monkeypatch)
    app = application(db, provider.remote)

    async def svc():
        async with db() as session:
            yield provider.service(session)

    app.dependency_overrides[capability_routes.service] = svc
    owner = OWNER
    app.dependency_overrides[get_web_current_user] = lambda: principal(owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as http:
        catalog = (
            await http.get(
                "/api/workbench/method-skill-center/installations/connection"
            )
        ).json()
        assert catalog["services"] and all(
            s["authentication"] == ["oauth"] for s in catalog["services"]
        )

        policy = catalog["services"][0]["authorization"]
        assert policy == dict(
            scopes=["use"],
            required=["use"],
            provider_id="mcp",
            basis_digest=provider.request()["basis_digest"],
        )
        assert (
            await http.post(
                BASE + "/oauth/start", json=dict(**provider.request(), name="removed")
            )
        ).status_code == 404
        assert (
            await http.post(
                AUTH,
                json={**provider.request(), "name": "stale", "basis_digest": "0" * 64},
            )
        ).status_code == 409

        async def status(response):
            assert response.status_code == 303
            op = parse_qs(urlsplit(response.headers["location"]).query)["operation"][0]
            return (await http.get(CENTER + "/connection-results/" + op)).json()[
                "status"
            ]

        async def start():
            res = await http.post(
                AUTH,
                json={**provider.request(), "name": "MCP", "locale": "en"},
            )
            assert res.status_code == 200, res.text
            return provider.grant(res.json())

        async def finish(state, **params):
            return await http.get(
                BASE + "/oauth/mcp/callback",
                params={"state": state, "code": state, **params},
            )

        state = await start()
        declined = await http.get(
            BASE + "/oauth/mcp/callback",
            params={"state": state, "error": "access_denied"},
        )
        assert declined.status_code == 303 and await status(declined) == "denied"
        assert (await finish(state)).status_code == 409 and not provider.grants
        state = await start()
        failed = await http.get(
            BASE + "/oauth/mcp/callback",
            params={"state": state, "error": "server_error"},
        )
        assert await status(failed) == "unavailable" and not provider.grants
        state = await start()
        owner = OTHER
        assert (await finish(state)).status_code == 409
        owner = OWNER
        assert (
            await status(await finish(state, iss="https://wrong.example"))
            == "unavailable"
        )
        assert (await finish(state)).status_code == 409 and not provider.grants
        state = await start()
        async with db() as s:
            await s.execute(text("UPDATE workbench_mcp_oauth SET expires_at=now()"))
            await s.commit()
        assert await status(await finish(state)) == "expired" and not provider.grants
        state = await start()
        result = await finish(state)
        assert result.status_code == 303 and result.headers["location"].startswith(
            ORIGIN + "/en/workbench/methods?kind=mcp&asset="
        )
        issued = len(provider.grants)
        repeated = await finish(state)
        assert (
            repeated.status_code == 303
            and repeated.headers["location"] == result.headers["location"]
        )
        assert len(provider.grants) == issued
        assert (await finish(state, code="changed")).status_code == 409
        [row] = (
            await http.post(
                "/api/workbench/method-skill-center/resources/search",
                json={"kind": "mcp"},
            )
        ).json()["items"][:1]
        public = (
            await http.get(
                "/api/workbench/method-skill-center/installations/connection",
                params={"asset_id": row["id"], "revision": row["revision"]},
            )
        ).json()
        assert "test-access-" not in json.dumps(
            public
        ) and "test-refresh-" not in json.dumps(public)
        asset = public["asset"]
        assert asset["detail"]["oauth"]["account_id"] == "external-one"
        assert (
            await http.post(
                "/api/workbench/method-skill-center/connections",
                json=body().model_dump(mode="json"),
            )
        ).status_code == 409
    provider.account = "external-two"
    async with db() as s:
        switch = provider.service(s)
        body2 = OAuthStart(
            **provider.request(),
            name="other",
            connection_id=asset["id"],
            revision=asset["revision"],
        )
        state = provider.grant(await switch.oauth.start(OWNER, body2))
        await switch.oauth.finish(OWNER, "mcp", state, None, state, False)
        check = await switch.repo.setup_result(OWNER, body2.operation_id)
        assert check.status == "different_account" and check.revocation == "confirmed"
        assert check.connection_id is None and not provider.remote.calls
    second = await provider.connect("mcp")
    assert second["id"] != asset["id"]
    async with db() as s:
        stored = await WorkbenchRepository(s).capability_asset(OWNER, asset["id"])
        assert (
            stored["revision"] == asset["revision"]
            and stored["detail"]["oauth"]["account_id"] == "external-one"
        )
        assert "secret" not in stored and stored["credential_ref"]
        record, _ = await WorkbenchRepository(s).account_credential(OWNER, stored)
        assert "test-access-" not in record.ciphertext
    provider.account = "external-one"
    again = await provider.connect("mcp", asset)
    assert again["revision"] == asset["revision"] + 1
    with pytest.raises(CapabilityReauthRequired):
        await provider.lease(asset)


async def test_actual_approved_operation_uses_bound_account(db, monkeypatch):
    p = Provider(db, monkeypatch)
    _, _, sid = await seed(db)
    asset = await p.connect()
    key = tool_key(asset["id"], asset["detail"]["tools"][0]["name"])
    async with db() as s:
        svc = p.service(s)
        current = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=current["revision"],
                tool_proofs=selected_proofs(current, key),
                purpose="Get one result",
            ),
        )
        runtime = await svc.turns.prepare(OWNER, sid)
        token = runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        args = {"to": "recipient"}
        req = await request_call(svc, sid, token, key, args)
        call = await svc.repo.capability_call(OWNER, req["call_id"])
        assert not p.tasks and not p.remote.calls
        p.expire()
        done = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert done["status"] == "succeeded", done
        assert "private" not in json.dumps(done, default=str)
        await svc.actions.decide(OWNER, call["id"], approval(call))
        assert p.remote.calls == [(URL, "test-access-2", "send", args)]
        assert p.grants == ["authorization_code", "refresh_token"]


@pytest.mark.parametrize("disconnect", [False, True])
async def test_parallel_rotation_and_local_disconnect_wins(db, monkeypatch, disconnect):
    p = Provider(db, monkeypatch)
    asset = await p.connect()
    p.expire()
    p.resume.clear()
    one = asyncio.create_task(p.lease(asset))
    await asyncio.wait_for(p.started.wait(), 3)
    two = asyncio.create_task(p.lease(asset))
    try:
        if disconnect:
            async with db() as s:
                svc = p.service(s)
                removed = await confirm(
                    svc, OWNER, asset["id"], "disconnect", asset["revision"]
                )
                assert removed.external == "unconfirmed"
    finally:
        p.resume.set()
    result = await asyncio.gather(one, two, return_exceptions=True)
    assert p.grants.count("refresh_token") == 1
    if disconnect:
        assert all(isinstance(x, CapabilityReauthRequired) for x in result)
        assert p.revoked == [
            "test-refresh-1",
            "test-access-1",
            "test-refresh-2",
            "test-access-2",
        ]
        with pytest.raises(CapabilityReauthRequired):
            await p.lease(asset)
    else:
        assert not isinstance(result[0], BaseException)
        assert result[0] == result[1] and result[0][1] == "test-access-2"


@pytest.mark.parametrize(
    "mode", ["no_refresh", "revoked", "account_change", "scope_change", "remote_401"]
)
async def test_expired_or_revoked_grant_cannot_authorize_next_call(
    db, monkeypatch, mode
):
    p = Provider(db, monkeypatch)
    p.issue_refresh = mode != "no_refresh"
    asset = await p.connect()
    if mode != "remote_401":
        p.expire()
    p.deny_refresh = mode == "revoked"
    if mode == "remote_401":
        p.remote.call = AsyncMock(side_effect=CapabilityReauthRequired("401"))
    if mode == "account_change":
        p.account = "external-two"
    if mode == "scope_change":
        p.scopes = ""
    async with db() as s:
        svc = p.service(s)
        from operation_defaults_fixture import choose_defaults

        await choose_defaults(svc, OWNER, asset)
        fence = AsyncMock()
        with pytest.raises(CapabilityReauthRequired):
            await svc.oauth.call(
                OWNER,
                asset,
                {"revision": 1, "tool": TOOLS[0], "arguments": {"to": "one"}},
                before_send=fence,
            )
        assert fence.await_count == int(mode == "remote_401")
        current = await svc.repo.capability_asset(OWNER, asset["id"])
        assert (
            current["status"] == "reauth_required" and current["credential_ref"] is None
        )
        assert not any(
            (await svc.repo.connection_defaults(OWNER))[asset["id"]]["choices"].values()
        )
        assert (
            "default_selected" not in current
            and current["revision"] > asset["revision"]
        )
    with pytest.raises(CapabilityReauthRequired):
        await p.lease(asset)


async def test_rewrap_preserves_pending_authorization_rotating_claim_and_old_bearer(
    db, monkeypatch
):
    from cryptography.fernet import Fernet, InvalidToken

    from app.infrastructure.workbench.connection_keys import (
        ConnectionKeys,
        rotate_connection_keys,
    )

    p = Provider(db, monkeypatch)
    previous, primary = Fernet.generate_key(), Fernet.generate_key()
    old = ConnectionKeys([previous])
    ring = ConnectionKeys([primary, previous])
    original = p.service

    def service(s):
        svc = original(s)
        svc.cipher = svc.oauth.cipher = ring
        return svc

    monkeypatch.setattr(p, "service", service)
    async with db() as s:
        svc = p.service(s)
        svc.cipher = svc.oauth.cipher = old
        pending = p.grant(
            await svc.oauth.start(OWNER, OAuthStart(**p.request(), name="Pending"))
        )
        first = p.grant(
            await svc.oauth.start(OWNER, OAuthStart(**p.request(), name="First"))
        )
        await svc.oauth.finish(OWNER, "mcp", first, None, first, False)
        asset = (await svc.repo.capability_assets(OWNER))[0]
        legacy = Capabilities(WorkbenchRepository(s), Remote(), old)
        records = mcp_fixture.service(mcp_fixture.RECORDS)
        mcp_fixture.directory(
            monkeypatch, mcp_fixture.service(URL, oauth=True), records
        )
        bearer = await legacy.library.create_connection(
            OWNER, body().model_copy(update={"service_id": records.service_id})
        )
    p.expire()
    p.resume.clear()

    async def rotating_worker():
        async with db() as s:
            worker = p.service(s)
            worker.oauth.cipher = ConnectionKeys([previous, primary])
            return await worker.oauth.credential(OWNER, asset["id"], 1)

    one = asyncio.create_task(rotating_worker())
    await asyncio.wait_for(p.started.wait(), 3)
    try:
        async with db() as s, s.begin():
            assert await rotate_connection_keys(s, ring) == 3
    finally:
        p.resume.set()
    assert (await one)[1] == "test-access-2"
    async with db() as s, s.begin():
        # A worker that still writes the old primary must be upgraded before retirement.
        assert await rotate_connection_keys(s, ring) == 1
        assert await rotate_connection_keys(s, ring) == 0
    async with db() as s:
        svc = p.service(s)
        svc.cipher = svc.oauth.cipher = ConnectionKeys([primary])
        assert (await svc.oauth.credential(OWNER, asset["id"], 1))[1] == "test-access-2"
        await svc.oauth.finish(OWNER, "mcp", pending, None, pending, False)
        raw = await svc.repo.capability_asset(OWNER, bearer["id"])
        assert await svc.library.bearer(OWNER, raw) == "only-server-knows"
        record, _ = await svc.repo.account_credential(OWNER, raw)
        with pytest.raises(InvalidToken):
            old.decrypt(record.ciphertext.encode())


async def test_interrupted_rotation_is_never_replayed(db, monkeypatch):
    p = Provider(db, monkeypatch)
    asset = await p.connect()
    p.expire()
    p.resume.clear()
    first = asyncio.create_task(p.lease(asset))
    await asyncio.wait_for(p.started.wait(), 3)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    p.expire()
    with pytest.raises(CapabilityReauthRequired):
        await p.lease(asset)
    assert p.grants.count("refresh_token") == 1


def test_oauth_callback_access_log_omits_all_parameters():
    from app.application.sensitive_paths import redact_sensitive_path

    path = BASE + "/oauth/agent/callback"
    assert redact_sensitive_path(path + "?state=test-state&code=test-code") == path


def test_connection_preview_resolves_required_optional_and_missing_versions():
    from types import SimpleNamespace as Node

    from app.application.workbench.formal_method_catalog import connection_preview

    def ref(name):
        return Node(method_id=name, version=1, digest=name)

    def requirement(service):
        return Node(
            requirement_id=service,
            data_transfer=Node(destination=service),
            capability_ref=service,
            version="1",
        )

    def leaf(*services):
        return Node(
            procedure=Node(kind="tool"),
            access_requirements=[requirement(s) for s in services],
        )

    def choice(required, *children):
        return Node(
            always_required=required,
            inputs={},
            candidates=[ref(child) for child in children],
        )

    def group(*steps):
        return Node(
            procedure=Node(kind="orchestration", steps=steps), access_requirements=[]
        )

    definitions = {
        (name, 1, name): item
        for name, item in {
            "root": group(choice(True, "nested"), choice(False, "optional")),
            "nested": group(choice(True, "a", "b")),
            "a": leaf("common", "branch"),
            "b": leaf("common"),
            "optional": leaf("extra"),
        }.items()
    }
    result = connection_preview(ref("root"), definitions)
    assert result["complete"] and {
        s["url"]: s["required"] for s in result["services"]
    } == {"common": True, "branch": False, "extra": False}
    parent = definitions[("root", 1, "root")]
    parent.access_requirements = [
        requirement("resource"),
        requirement("unused-ceiling"),
    ]
    parent.procedure.steps[0].inputs["record"] = Node(
        binding=Node(source="resource", requirement_id="resource")
    )
    services = connection_preview(ref("root"), definitions)["services"]
    assert any(item["required"] and item["url"] == "resource" for item in services)
    assert all(item["url"] != "unused-ceiling" for item in services)
    parent.procedure.steps[0].inputs.clear()
    # Alternatives use different reviewed capabilities on the same service account.
    definitions[("b", 1, "b")].access_requirements[
        0
    ].capability_ref = "alternate-operation"
    same_service = connection_preview(ref("root"), definitions)["services"]
    assert all(item["required"] for item in same_service if item["url"] == "common")
    del definitions[("b", 1, "b")]
    result = connection_preview(ref("root"), definitions)
    assert not result["complete"] and not any(s["required"] for s in result["services"])


async def test_local_tls_exchange_account_task_and_revocation(
    db, monkeypatch, tmp_path
):
    """Use actual TLS, Host, SNI, form posts and JSON-RPC on a loopback provider."""
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    p = Provider(db, monkeypatch)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "oauth fixture")])
    hosts = ["issuer.example.test", "agent.example.test", "tools.example.test"]
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(p.now - timedelta(minutes=1))
        .not_valid_after(p.now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host) for host in hosts]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    (tmp_path / "cert").write_bytes(pem)
    (tmp_path / "key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp_path / "cert", tmp_path / "key")
    sni = []
    tls.set_servername_callback(lambda _, host, ctx: sni.append(host))
    verified = ssl.create_default_context(cadata=pem.decode())
    paths = []

    async def serve(reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
            method, path, _ = head[0].split()
            headers = httpx.Headers(
                [
                    (key, value)
                    for line in head[1:]
                    if line
                    for key, _, value in [line.partition(": ")]
                ]
            )
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            req = httpx.Request(
                method,
                "https://192.0.2.1" + path,
                headers=headers,
                content=body,
                extensions={"sni_hostname": sni[-1]},
            )
            result = await p.respond(req)
            paths.append(path)
            writer.write(
                f"HTTP/1.1 {result.status_code} OK\r\nContent-Type: application/json\r\nContent-Length: {len(result.content)}\r\nConnection: close\r\n\r\n".encode()
                + result.content
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=tls)
    port = server.sockets[0].getsockname()[1]

    class LoopbackPort(httpx.AsyncBaseTransport):
        async def __aenter__(self):
            self.inner = httpx.AsyncHTTPTransport(verify=verified)
            return self

        async def handle_async_request(self, request):
            request.url = request.url.copy_with(host="127.0.0.1", port=port)
            return await self.inner.handle_async_request(request)

        async def aclose(self):
            await self.inner.aclose()

    p.transport = adapter.OAuthTransport(transport=LoopbackPort())
    async with server:
        await p.connect()
        _, _, sid = await seed(db)
        asset, sent = await historical(p, sid, remote_id="wire-task")
        p.expire()
        async with db() as session:
            svc = p.service(session)
            history = ExternalHistory(svc)
            view = await current(history, asset)
            result = await history.act(
                OWNER, asset["id"], sent["id"], receipt_action(view)
            )
            assert (
                result["remote_id"] == "wire-task"
                and result["remote_state"] == "TASK_STATE_COMPLETED"
            )
            assert not result["can_cancel"] and not result["can_check"]
            receipt = await confirm(svc, OWNER, asset["id"], "disconnect", 1)
            assert receipt.external == "revoked"
    assert paths == [
        "/token",
        "/me",
        "/token",
        "/me",
        "/me",
        "/rpc",
        "/revoke",
        "/revoke",
    ]
    assert sni == [hosts[i] for i in (0, 2, 0, 1, 1, 1, 0, 0)]


async def test_provider_revocation_unconfirmed_still_disables_account_and_old_prompt(
    db, monkeypatch
):
    p = Provider(db, monkeypatch)
    _, _, sid = await seed(db)
    asset = await p.connect("mcp")
    key = tool_key(asset["id"], "send")
    async with db() as session:
        svc = p.service(session)
        selected = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selected["revision"],
                tool_proofs=selected_proofs(selected, key),
                purpose="Notify",
            ),
        )
        runtime = await svc.turns.prepare(OWNER, sid)
        token = runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
        prompt = await request_call(svc, sid, token, key, {"to": "recipient"})
        call = await svc.repo.capability_call(OWNER, prompt["call_id"])

        async def unavailable(*args, **kwargs):
            raise CapabilityError("Provider unavailable")

        monkeypatch.setattr(p.transport, "revoke", unavailable)
        removed = await confirm(svc, OWNER, asset["id"], "disconnect", 1)
        assert removed.status == "disconnected" and removed.external == "unconfirmed"
        p.account = "external-two"
        second = await p.connect("mcp")
        assert second["id"] != asset["id"]
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, call["id"], approval(call))
        assert not p.remote.calls
        assert (
            await svc.repo.mcp_connection_receipt(
                OWNER, asset["id"], removed.operation_id
            )
            == removed
        )


async def historical(p, sid, *, remote_id: str | None = "remote-id", status=None):
    """Insert a pre-closure submission without invoking any external tool."""
    provider = p.providers[0] = p.providers[0].model_copy(
        update={"tool_scopes": {n: ("use",) for n in A2A_TOOLS}}
    )
    p.operations = (OPERATION,) + tuple(
        AGENT_OP.model_copy(
            update={
                "tool_name": name,
                "operation": name,
                "effect": {"a2a_submit_task": "send", "a2a_cancel_task": "write"}.get(
                    name, "read"
                ),
                "descriptor_digest": digest(descriptor),
            }
        )
        for name, descriptor in A2A_TOOLS.items()
    )
    account = p.account
    aid, cid = str(uuid4()), str(uuid4())
    p.context = str(uuid5(NAMESPACE_URL, f"knowbench:a2a:context:{cid}"))
    async with p.db() as session:
        svc = p.service(session)
        auth = {
            "provider_id": provider.provider_id,
            "protocol": "a2a",
            "issuer": provider.issuer,
            "account_id": account,
            "scopes": ["use"],
        }
        from app.domain.workbench.connection_credentials import seal

        creds = {
            "binding": provider.binding(),
            "access": "test-access-old",
            "refresh": "test-refresh-old",
            "expires": (p.now + timedelta(seconds=60)).timestamp(),
        }
        entry = {
            "id": aid,
            "owner_actor_id": OWNER,
            "kind": "connection",
            "name": "Account",
            "status": "active",
            "request_id": "old:" + aid,
            "request_digest": digest(aid),
            "detail": {
                "account_label": account,
                "url": A2A,
                "oauth": auth,
                "tools": list(A2A_TOOLS.values()),
                "auth": "oauth",
                "checked_at": p.now.isoformat(),
            },
        }
        asset = await svc.repo.capability_insert(
            entry, credential=seal(svc.oauth.cipher, OWNER, aid, entry["detail"], creds)
        )
        tool = A2A_TOOLS["a2a_submit_task"]
        detail = {
            "approval_token": "opaque-historical-approval",
            "revision": 1,
            "tool": tool,
            "arguments": {"text": "Private content"},
            "account_label": account,
            "connection_id": aid,
            "source_asset_id": aid,
            "operation": {"data_transfer": {"destination": A2A}},
        }
        if remote_id:
            detail["result"] = {
                "structuredContent": {
                    "id": remote_id,
                    "state": "TASK_STATE_WORKING",
                    "submission_call_id": cid,
                }
            }
        async with svc.repo.transaction():
            sent = await svc.repo.add_call(
                {
                    "kind": "tool",
                    "origin": "managed",
                    "owner_actor_id": OWNER,
                    "session_id": sid,
                    "id": cid,
                    "call_key": "old:" + cid,
                    "source_asset_id": aid,
                    "connection_id": aid,
                    "registration_id": digest(["a2a", A2A, tool["name"]]),
                    "registration_digest": digest(tool),
                    "digest": digest(detail),
                    "status": status or ("succeeded" if remote_id else "unknown"),
                    "detail": detail,
                }
            )
    return asset, sent


async def current(history, asset):
    return (await history.submissions(OWNER, asset["id"], None, None, 10))[
        "submissions"
    ][0]


def receipt_action(view, action: Literal["check", "cancel"] = "check"):
    return ReceiptAction(
        action=action,
        session_id=view["session_id"],
        snapshot=view["snapshot"],
        revision=1,
    )


@pytest.mark.parametrize("lost_reply", [True, False])
async def test_a2a_dispatch_and_recover_without_duplicate_send(
    db, monkeypatch, lost_reply
):
    p = Provider(db, monkeypatch)
    _, _, sid = await seed(db)
    asset, sent = await historical(
        p, sid, remote_id=None if lost_reply else "remote-id"
    )
    events = []
    task = {
        "id": "remote-id",
        "contextId": p.context,
        "status": {"state": "TASK_STATE_WORKING"},
        "history": [
            {
                "role": "ROLE_USER",
                "messageId": str(
                    uuid5(NAMESPACE_URL, "knowbench:a2a:message:" + sent["id"])
                ),
            }
        ],
    }

    async def respond(req):
        if req.url.path != "/rpc":
            return await p.respond(req)
        call = json.loads(req.content)
        assert req.headers["A2A-Version"] == "1.0"
        method, params = call["method"], call["params"]
        events.append(method)
        result = task
        if method == "ListTasks":
            assert params["contextId"] == p.context
            result = {"tasks": [task], "totalSize": 1}
        elif method == "CancelTask":
            assert params == {"id": "remote-id"}
            task["status"]["state"] = "TASK_STATE_CANCELED"
        else:
            assert method == "GetTask" and params == {
                "id": "remote-id",
                "historyLength": 0,
            }
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": call["id"], "result": result}
        )

    p.transport = adapter.OAuthTransport(transport=httpx.MockTransport(respond))
    async with db() as session:
        svc = p.service(session)
        history = ExternalHistory(svc)
        view = await current(history, asset)

        async def act(body):
            return await history.act(OWNER, asset["id"], sent["id"], body)

        assert view["can_check"] and view["can_cancel"] != lost_reply
        if lost_reply:
            with pytest.raises(CapabilityError):
                await act(receipt_action(view, "cancel"))
            view = await act(receipt_action(view))
            assert view["remote_id"] == "remote-id"
        read = await act(receipt_action(view))
        assert read["remote_state"] == "TASK_STATE_WORKING"
        cancel = receipt_action(read, "cancel")
        canceled = await act(cancel)
        assert (
            canceled["remote_state"] == "TASK_STATE_CANCELED"
            and not canceled["can_cancel"]
        )
        with pytest.raises(CapabilityError):
            await act(cancel)
        assert events == [
            *(["ListTasks"] if lost_reply else []),
            "GetTask",
            "CancelTask",
        ]
        assert await svc.repo.capability_call(OWNER, sent["id"]) == sent


async def test_closed_a2a_rejects_new_and_queued_actions(db, monkeypatch):
    from test_formal_method_admission_db import validation_request

    from app.application.workbench.formal_methods import FormalMethods
    from app.application.workbench.formal_test_runs import FormalExecutions
    from app.domain.workbench.formal_adapter import (
        host_kind,
        live_registration,
        retained_registration,
    )
    from app.domain.workbench.formal_method_admission_generated import (
        FormalMethodSource,
    )

    p = Provider(db, monkeypatch)
    _, _, sid = await seed(db)
    asset, sent = await historical(p, sid, remote_id=None, status="awaiting_approval")
    async with db() as session:
        svc = p.service(session)
        oauth = svc.oauth
        with pytest.raises(ValueError):
            OAuthStart.model_validate(dict(provider_id="a2a", name="Closed"))
        with pytest.raises(CapabilityError, match="External delegation"):
            await oauth.finish(OWNER, "a2a", "old", None, "code", False)
        with pytest.raises(CapabilityError):
            await oauth.tools(p.providers[0], "unused", ["use"])
        from app.domain.workbench.capabilities import public_asset

        assert not public_asset((await svc.repo.capability_assets(OWNER))[0])["detail"][
            "tools"
        ]
        assert not svc.formal_sources._sources(asset, "author", now=p.now)
        selected = await svc.choices.selection(OWNER, sid)
        assert not selected["operation_accounts"]
        for name, tool in A2A_TOOLS.items():
            key = tool_key(asset["id"], name)
            with pytest.raises(CapabilityError):
                await svc.choices.save_selection(
                    OWNER,
                    sid,
                    SelectionPut(
                        revision=selected["revision"],
                        tool_proofs={key: "f" * 64},
                        purpose="closed",
                    ),
                )

            with pytest.raises(CapabilityError):
                await oauth.call(
                    OWNER,
                    asset,
                    {**sent["detail"], "tool": tool},
                    before_send=AsyncMock(),
                )
            source = FormalMethodSource(
                asset_id=asset["id"],
                asset_revision=1,
                kind="a2a",
                source=A2A,
                entry=name,
                version="1",
                digest="sha256:" + digest(tool),
                license_basis="pending",
            )
            request = validation_request(source.model_dump(mode="json"))
            with pytest.raises(CapabilityError):
                host_kind(source)
            with pytest.raises(CapabilityError):
                live_registration(request.draft, asset)
            with pytest.raises(CapabilityError):
                retained_registration(request.draft, tool)
            with pytest.raises(CapabilityError):
                FormalMethods.require_supported_graph(request.draft)
            with pytest.raises(CapabilityError):
                await FormalExecutions(svc.repo, svc).accept(request, caller="knowlab")
        with pytest.raises(CapabilityError):
            await svc.actions.decide(OWNER, sent["id"], approval(sent))
        with pytest.raises(CapabilityError):
            await svc.delivery.send(OWNER, sent, asset, sent["detail"])
        assert not p.tasks and not p.remote.calls and not p.grants


@pytest.mark.parametrize("stage", ["identity", "capability_insert"])
async def test_first_connection_returns_issued_tokens_after_local_failure(
    db, monkeypatch, stage
):

    provider = Provider(db, monkeypatch)
    async with db() as session:
        svc = provider.service(session)
        state = provider.grant(
            await svc.oauth.start(
                OWNER, OAuthStart(**provider.request(), name="Incomplete")
            )
        )
        target = svc.repo if stage == "capability_insert" else svc.oauth
        monkeypatch.setattr(
            target, stage, AsyncMock(side_effect=RuntimeError("fixture unavailable"))
        )
        first = await svc.oauth.finish(OWNER, "mcp", state, None, state, False)
        assert first == await svc.oauth.finish(OWNER, "mcp", state, None, state, False)
        [result] = (await svc.repo.setup_results(OWNER, None)).items
        assert (
            result.status == "external_unconfirmed"
            and result.revocation == "confirmed"
            and result.granted == ["use"]
        )
        assert not await svc.repo.capability_assets(OWNER)
        assert provider.revoked == ["test-refresh-1", "test-access-1"]


async def test_external_history_routes_limit_to_exact_work_account_and_current_rights(
    db, monkeypatch
):
    p = Provider(db, monkeypatch)
    _, _, sid = await seed(db)
    first, sent = await historical(p, sid)
    p.account = "external-two"
    second, another = await historical(p, sid)
    app = application(db, p.remote)

    async def svc():
        async with db() as session:
            yield p.service(session)

    app.dependency_overrides[capability_routes.service] = svc
    who = OWNER
    app.dependency_overrides[get_web_current_user] = lambda: principal(who)
    path = BASE + "/external-accounts"
    original = path + "/" + first["id"] + "/submissions"
    other = path + "/" + second["id"] + "/submissions"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as http:
        catalog = (
            await http.get(
                "/api/workbench/method-skill-center/installations/connection"
            )
        ).json()
        assert not any(s.get("protocol") == "a2a" for s in catalog["services"])
        assert catalog["asset"] is None and "assets" not in catalog
        assert (
            await http.post(AUTH, json={"provider_id": "a2a", "name": "x"})
        ).status_code == 422
        response = await http.get(path, params={"status": "active", "limit": 1})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        newest = response.json()
        assert newest["accounts"][0]["id"] == second["id"]
        cursor = newest["next"]
        page2 = (
            await http.get(
                path, params={"at": cursor["at"], "after": cursor["id"], "limit": 1}
            )
        ).json()
        assert page2["accounts"][0]["id"] == first["id"] and not page2["next"]
        assert (await http.get(path, params={"status": "disabled"})).json()[
            "accounts"
        ] == []
        assert (await http.get(path, params={"after": first["id"]})).status_code == 409
        details = await http.get(original)
        assert details.status_code == 200, details.text
        for word in (
            "Private content",
            "opaque-historical",
            "test-access",
            "test-refresh",
            "secret",
            "authorization_url",
        ):
            assert word not in details.text + response.text
        view = details.json()["submissions"][0]
        assert view["can_check"] and view["id"] == sent["id"]
        body = receipt_action(view).model_dump(mode="json")
        url = original + "/" + sent["id"]
        assert (
            await http.post(url, json={**body, "remote_id": "arbitrary"})
        ).status_code == 422
        assert (
            await http.post(url, json={**body, "session_id": str(uuid4())})
        ).status_code == 403
        assert (await http.post(other + "/" + sent["id"], json=body)).status_code == 403
        assert (
            await http.post(other + "/" + another["id"], json=body)
        ).status_code == 409
        who = OTHER
        assert (await http.get(path)).json()["accounts"] == []
        assert (await http.get(original)).status_code == 404
        assert (await http.post(url, json=body)).status_code == 404
        who = OWNER
        # Even a still-current token must match the service account again.
        assert (await http.post(url, json=body)).status_code == 409
        assert not (await http.get(original)).json()["submissions"][0]["can_cancel"]
        assert not p.tasks and not p.grants
        path = "/api/workbench/method-skill-center/connections/" + second["id"]
        review = (await http.get(path + "/impact?action=disconnect")).json()
        receipt = await http.post(
            path + "/changes",
            json=dict(
                action="disconnect",
                revision=1,
                basis=review["basis"],
                operation_id=str(uuid4()),
            ),
        )
        assert receipt.status_code == 200, receipt.text
        old = (await http.get(other)).json()["submissions"][0]
        assert old["remote_state"] == "TASK_STATE_WORKING" and not old["can_check"]


@pytest.mark.parametrize(
    "failure",
    ["wrong_context", "wrong_message", "multiple", "unknown_state", "cancel_timeout"],
)
async def test_no_acceptance_or_resend_from_uncertain_external_receipt(
    db, monkeypatch, failure
):
    p = Provider(db, monkeypatch)
    _, _, sid = await seed(db)
    cancel = failure == "cancel_timeout"
    asset, sent = await historical(p, sid, remote_id="remote-id" if cancel else None)
    events = []

    async def respond(req):
        if req.url.path != "/rpc":
            return await p.respond(req)
        message = json.loads(req.content)
        events.append(message["method"])
        if cancel:
            raise httpx.ReadTimeout("Lost after cancellation")
        task = {
            "id": "unexpected",
            "status": {
                "state": "unverified"
                if failure == "unknown_state"
                else "TASK_STATE_COMPLETED"
            },
            "contextId": "other" if failure == "wrong_context" else p.context,
            "history": [
                {
                    "role": "ROLE_USER",
                    "messageId": "other"
                    if failure == "wrong_message"
                    else str(
                        uuid5(NAMESPACE_URL, "knowbench:a2a:message:" + sent["id"])
                    ),
                }
            ],
        }
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {"tasks": [task, task] if failure == "multiple" else [task]},
            },
        )

    p.transport = adapter.OAuthTransport(transport=httpx.MockTransport(respond))
    async with db() as s:
        svc = p.service(s)
        h = ExternalHistory(svc)
        body = receipt_action(await current(h, asset), "cancel" if cancel else "check")
        for _ in range(2):
            with pytest.raises(CapabilityError):
                await h.act(OWNER, asset["id"], sent["id"], body)
        view = await current(h, asset)
        assert (
            view["latest_status"] == "unknown"
            and not view["can_cancel"]
            and view["can_check"]
        )
        assert (
            view["remote_state"] != "TASK_STATE_COMPLETED"
            and view["cancel_requested"] == cancel
        )
        assert events == ["CancelTask" if cancel else "ListTasks"]
        assert await svc.repo.capability_call(OWNER, sent["id"]) == sent


@pytest.mark.parametrize("action", ["cancel", "expired", "offline", "profile"])
async def test_authorization_before_exchange_never_reopens(db, monkeypatch, action):
    provider = Provider(db, monkeypatch)
    async with db() as s:
        svc = provider.service(s)
        request = OAuthStart(**provider.request(), name="cancel me")
        op = request.operation_id
        state = provider.grant(await svc.oauth.start(OWNER, request))
        from app.domain.workbench.errors import NotFound, StaleStateVersion

        with pytest.raises(StaleStateVersion):
            await svc.oauth.start(OWNER, request)
        with pytest.raises(NotFound):
            await svc.repo.setup_result(OTHER, op)
        with pytest.raises(CapabilityError):
            await svc.oauth.cancel(OTHER, op)
        original = await svc.repo.setup_result(OWNER, op)
        assert original.status == "authorizing" and original.requested == ["use"]
        if action == "cancel":
            assert (await svc.oauth.cancel(OWNER, op)).status == "cancelled"
        elif action == "expired":
            await s.execute(text("UPDATE workbench_mcp_oauth SET expires_at=now()"))
            await s.commit()
            assert (await svc.repo.setup_result(OWNER, op)).status == "expired"
            await svc.oauth.start(
                OWNER, OAuthStart(**provider.request(), name="a separate request")
            )
        elif action == "offline":
            mcp_fixture.directory(monkeypatch)
        else:
            svc.oauth.providers["mcp"] = provider.providers[1].model_copy(
                update={"scopes": ("use", "changed")}
            )
        url = await svc.oauth.finish(OWNER, "mcp", state, None, state, False)
        assert str(op) in url and state not in url
        assert url == await svc.oauth.finish(OWNER, "mcp", state, None, state, False)
        result = await svc.oauth.cancel(OWNER, op)
        assert (
            result.status
            == dict(
                cancel="cancelled",
                expired="expired",
                profile="unavailable",
                offline="unavailable",
            )[action]
        )
        assert (
            not result.connection_id and result.finished_at and result.granted is None
        )
        assert (
            not provider.grants and not provider.revoked and not provider.remote.calls
        )
        assert not await s.scalar(
            text("SELECT verifier FROM workbench_mcp_oauth WHERE operation_id=:op"),
            {"op": op},
        )


@pytest.mark.parametrize("loss", ["listing", "commit", "callback"])
async def test_authorization_recovery_keeps_verified_grant(db, monkeypatch, loss):
    provider = Provider(db, monkeypatch)
    seen = []
    provider.providers[1] = provider.providers[1].model_copy(
        update={"scopes": ("use", "profile")}
    )
    async with db() as s:
        svc = provider.service(s)
        req = OAuthStart(**provider.request(), name="test office")
        state = provider.grant(await svc.oauth.start(OWNER, req))
        commit = s.commit
        discover = provider.remote.discover
        if loss == "commit":

            async def lost_ack():
                await commit()
                if seen:
                    return
                async with db() as peer:
                    if (
                        await WorkbenchRepository(peer).setup_result(
                            OWNER, req.operation_id
                        )
                    ).connection_id:
                        seen.append("commit")
                        raise ConnectionError("acknowledgement lost")

            monkeypatch.setattr(s, "commit", lost_ack)

        async def listing(url, token, *, record_page=None):
            async with db() as peer:
                repo = WorkbenchRepository(peer)
                item = await repo.setup_result(OWNER, req.operation_id)
                assert (
                    item.status == "discovering"
                    and item.discovery_id
                    and item.granted == ["use"]
                )
                account = await repo.capability_asset(OWNER, str(item.connection_id))
                assert account["credential_ref"] and account["detail"]["tools"] == []
            seen.append("listing")
            result = await discover(url, token, record_page=record_page)
            if loss == "listing":
                raise CapabilityError("page two offline")
            return result

        monkeypatch.setattr(provider.remote, "discover", listing)
        callback = await svc.oauth.finish(OWNER, "mcp", state, None, state, False)
        monkeypatch.setattr(s, "commit", commit)
        assert callback == await svc.oauth.finish(
            OWNER, "mcp", state, None, state, False
        )
        row = await svc.repo.setup_result(OWNER, req.operation_id)
        assert (
            row.status
            == dict(commit="connected", listing="incomplete", callback="connected")[
                loss
            ]
        )
        assert (
            row.requested == ["use", "profile"]
            and row.granted == ["use"]
            and row.revocation == "none"
        )
        assert str(row.connection_id) in callback
        assert seen == (["commit", "listing"] if loss == "commit" else ["listing"])
        [saved] = await svc.repo.capability_assets(OWNER)
        assert bool(saved["detail"]["tools"]) == (loss != "listing")
        assert (
            "credential_ref" not in saved
            and saved["revision"] == 1
            and row.discovery_id
        )
        stored = await svc.repo.capability_asset(OWNER, saved["id"])
        assert stored["credential_ref"]
        assert (
            not provider.revoked
            and provider.grants == ["authorization_code"]
            and not provider.remote.calls
        )


async def test_disconnect_or_repeated_callback_during_verification(db, monkeypatch):
    provider = Provider(db, monkeypatch)
    target = await provider.connect()
    async with db() as s:
        svc = provider.service(s)
        req = OAuthStart(
            **provider.request(), name="renew", connection_id=target["id"], revision=1
        )
        state = provider.grant(await svc.oauth.start(OWNER, req))
        identity = svc.oauth.identity

        async def delay(p, token):
            async with db() as peer:
                second = provider.service(peer)
                returned = await second.oauth.finish(
                    OWNER, "mcp", state, None, state, False
                )
                assert str(req.operation_id) in returned
                assert (
                    await second.oauth.cancel(OWNER, req.operation_id)
                ).status == "granted"
                await confirm(second, OWNER, target["id"], "disconnect", 1)
            return await identity(p, token)

        monkeypatch.setattr(svc.oauth, "identity", delay)
        await svc.oauth.finish(OWNER, "mcp", state, None, state, False)
        receipt = await svc.repo.setup_result(OWNER, req.operation_id)
        assert (
            receipt.status == "changed"
            and receipt.revocation == "confirmed"
            and receipt.connection_id is None
        )
        stored = await svc.repo.capability_asset(OWNER, target["id"])
        assert stored["status"] == "disconnected" and stored["credential_ref"] is None
        assert (
            len(provider.grants) == 2
            and len(provider.revoked) == 4
            and not provider.remote.calls
        )


@pytest.mark.parametrize("cause", ["refused", "unsupported", "timeout"])
async def test_exchange_failure_never_claims_an_unknown_grant_twice(
    db, monkeypatch, cause
):

    provider = Provider(db, monkeypatch)
    async with db() as s:
        svc = provider.service(s)
        req = OAuthStart(**provider.request(), name="exchange")
        state = provider.grant(await svc.oauth.start(OWNER, req))
        failure = AsyncMock(
            side_effect=CapabilityReauthRequired("invalid grant")
            if cause == "refused"
            else TimeoutError()
            if cause == "timeout"
            else None,
            return_value={"access_token": "unsupported", "token_type": "other"},
        )
        monkeypatch.setattr(svc.oauth.transport, "token", failure)
        location = await svc.oauth.finish(OWNER, "mcp", state, None, state, False)
        assert (
            await svc.oauth.finish(OWNER, "mcp", state, None, state, False) == location
        )
        assert failure.await_count == 1
        receipt = await svc.repo.setup_result(OWNER, req.operation_id)
        assert (
            receipt.status
            == dict(
                refused="rejected",
                unsupported="external_unconfirmed",
                timeout="unknown",
            )[cause]
        )
        assert receipt.revocation == ("none" if cause == "refused" else "manual")
        assert bool(receipt.finished_at) == (cause != "timeout")
        assert (
            not receipt.connection_id
            and not receipt.granted
            and not provider.remote.calls
        )
