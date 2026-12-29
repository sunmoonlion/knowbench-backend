"""A label cannot transfer an account's approvals or credential."""

from unittest.mock import AsyncMock
from uuid import uuid4

import mcp_services_fixture as directory
import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_capabilities_db import OWNER, Remote, body, service
from test_workbench_ledger_db import db as db

from app.application.workbench.mcp_refresh import refresh
from app.domain.workbench.capabilities import (
    CapabilityError,
    ConnectionCreate,
    ConnectionRenew,
)
from app.domain.workbench.mcp_refresh import RefreshRequest
from app.domain.workbench.mcp_services import McpService
from app.infrastructure.workbench.repository import WorkbenchRepository


def test_bearer_lookup_cannot_target_another_origin_or_accept_ambient_credentials():
    spec = directory.service(directory.MAIL)
    for url in (
        "https://other.example.test/me",
        "https://tools.example.test/me?secret=1",
        directory.MAIL,
        "http://tools.example.test/me",
        "https://x@tools.example.test/me",
    ):
        with pytest.raises(ValidationError):
            McpService.model_validate({**spec.model_dump(), "account_url": url})
    raw = body().model_dump()
    for update in (
        {"auth": "none"},
        {"token": None},
        {"token": "unexpected\r\nheader"},
    ):
        with pytest.raises(ValidationError):
            ConnectionCreate.model_validate({**raw, **update})
    with pytest.raises(ValidationError):
        ConnectionRenew.model_validate(dict(operation_id=str(uuid4()), revision=1))


@pytest.mark.parametrize("verified", [True, False])
async def test_new_identity_never_replaces_connection_or_reuses_rights(
    db, monkeypatch, verified
):
    if verified:
        await directory.enable_identity(db, monkeypatch)
    remote = Remote()
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote)
        account = await svc.library.create_connection(OWNER, body())
        uid = account["id"]
        assert account["detail"]["bearer_verified"] is verified
        assert "bearer_subject" not in account["detail"]
        old = await repo.capability_asset(OWNER, uid)
        remote.subject = "other-account"
        remote.discover = AsyncMock(wraps=remote.discover)
        with pytest.raises(CapabilityError, match="new connection") as failure:
            await svc.library.renew(
                OWNER,
                uid,
                ConnectionRenew(operation_id=uuid4(), revision=1, token="replacement"),
            )
        assert failure.value.code == (
            "capability_different_account" if verified else "capability_unavailable"
        )
        remote.discover.assert_not_awaited()
        fresh = await repo.capability_asset(OWNER, uid)
        assert (
            fresh["revision"] == 1 and fresh["credential_ref"] == old["credential_ref"]
        )
        if verified:
            receipt = await refresh(
                svc, OWNER, uid, RefreshRequest(operation_id=uuid4(), revision=1)
            )
            assert receipt.status == "incomplete"
            remote.discover.assert_not_awaited()
            account = await repo.capability_asset(OWNER, uid)
            assert (
                account["status"] == "reauth_required"
                and account["credential_ref"] is None
            )
        assert not remote.calls
        assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))


async def test_legacy_implicit_auth_and_empty_replacement_never_downgrade(db):
    from httpx import ASGITransport, AsyncClient
    from test_capability_routes_db import application

    remote = Remote()
    async with db() as session:
        asset = await service(
            WorkbenchRepository(session), remote
        ).library.create_connection(OWNER, body())
    remote.discover = AsyncMock(wraps=remote.discover)
    root = "/api/workbench/method-skill-center/"
    async with AsyncClient(
        transport=ASGITransport(application(db, remote)), base_url="http://testserver"
    ) as http:
        old = body("implicit-token").model_dump(mode="json", exclude={"auth"})
        for path, data in [
            ("connections", old),
            ("connections", {**old, "auth": "none"}),
            (
                "connections/" + asset["id"] + "/credential",
                dict(operation_id=str(uuid4()), revision=1),
            ),
            (
                "connections/" + asset["id"] + "/credential",
                dict(operation_id=str(uuid4()), revision=1, token=""),
            ),
        ]:
            response = await http.post(root + path, json=data)
            assert response.status_code == 422 and old["token"] not in response.text
        replaced = await http.post(
            root + "connections/" + asset["id"] + "/credential",
            json=dict(operation_id=str(uuid4()), revision=1, token="same-alias"),
        )
        assert replaced.status_code == 409
    remote.discover.assert_not_awaited()
    async with db() as session:
        row = await WorkbenchRepository(session).capability_asset(OWNER, asset["id"])
        assert row["revision"] == 1 and row["detail"]["auth"] == "bearer"
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_capability_assets")
            )
            == 1
        )
        assert (
            await session.scalar(text("SELECT count(*) FROM workbench_mcp_credentials"))
            == 1
        )
        assert not await session.scalar(text("SELECT count(*) FROM workbench_calls"))
