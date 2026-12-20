"""Service access does not grant a connection. Cover staff races on PostgreSQL."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from connection_change_fixture import confirm
from sqlalchemy import text
from test_runtime_issues_db import operator
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import empty_db as empty_db
from test_workbench_routes import principal

from app.application.dto import mcp_intake as dto
from app.application.errors.exceptions import AppException
from app.domain.workbench.mcp_services import McpService
from app.infrastructure.workbench import (
    mcp_deployments as deployments,
)
from app.infrastructure.workbench import (
    mcp_intake as intake,
)
from app.infrastructure.workbench.capability_mcp import RemoteMcp


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:6379/list",
        "https://127.0.0.1/doc",
        "https://mail.internal/",
        "https://example.org/a?X-Amz-Signature=1",
        "https://name:password@example.org/",
        "https://example.org/%74oken/secret",
        "https://example.org/?authorization=test",
        "https://example.org/?access_token=private",
        "file:///tmp/service",
        "https://x.example/#api_key=secret",
    ],
)
def test_no_nonpublic_documentation_or_credentials(url):
    with pytest.raises(ValueError):
        dto.Submission(operation_id=uuid4(), name="mail", documentation=url)


def test_public_auth_documentation_is_a_reference_only():
    dto.Submission(
        operation_id=uuid4(),
        name="Directory",
        documentation="https://example.org/docs/auth/start",
    )


def role(job):
    return operator().model_copy(update={"roles": (job,)})


def request():
    return dto.Submission(
        operation_id=uuid4(), name="Mail", documentation="https://example.org/docs"
    )


def reviewed():
    return McpService(
        service_id=uuid4(),
        revision=1,
        environment="test",
        name="Mail",
        provider="Office",
        purpose="Read",
        url="https://office.example/mcp",
        audience="personal",
        authentication=("bearer",),
    )


async def actors(factory, monkeypatch):
    user = principal(str(uuid4()))
    async with factory.begin() as session:
        await session.execute(
            text("""INSERT INTO auth_user(id,issuer,subject,organization,surface,active)
                VALUES (:id,:issuer,:subject,'sunmoonai','web',true)"""),
            dict(id=user.actor_id, issuer=user.issuer, subject=user.subject),
        )
    check = AsyncMock(
        return_value=SimpleNamespace(result="different", check_id=uuid4())
    )
    monkeypatch.setattr(
        "app.infrastructure.external.relationship.verify_relationship", check
    )
    return user, role(intake.REVIEW), role(intake.REVIEW), role(intake.OPS), check


async def run(factory, method, *args, **kwargs):
    async with factory() as db:
        return await method(db, *args, **kwargs)


async def test_two_operators_transfer_and_lost_receipts(empty_db, monkeypatch):
    db = empty_db
    user, a, b, ops, check = await actors(db, monkeypatch)
    other = principal(str(uuid4()))
    body = request()
    saved = await run(db, intake.submit, user, body)
    assert await run(db, intake.submit, user, body) == saved
    with pytest.raises(AppException):
        await run(db, intake.submit, user, body.model_copy(update={"name": "other"}))
    assert not await run(
        db, intake.receipt, other.actor_id, body.operation_id, role="web"
    )
    assert (await run(db, intake.desk, ops, queue="accepted")).items == []
    with pytest.raises(AppException):
        await run(db, intake.desk, ops, queue="unclaimed")
    queue = await run(db, intake.desk, a, queue="unclaimed", query="example.org")
    assert len(queue.items) == 1 and queue.items[0].request_id == saved.request_id

    async def review(who, cmd):
        return await run(
            db,
            intake.review,
            who,
            saved.request_id,
            cmd,
            service_by_id={}.get,
            peer=AsyncMock(return_value=b if who == a else a),
            check_staff=AsyncMock(return_value=who),
        )

    def claim():
        return dto.Review(action="claim", operation_id=uuid4(), revision=1)

    check.return_value.result = "unknown"
    with pytest.raises(AppException):
        await review(a, claim())
    check.return_value.result = "different"
    results = await asyncio.gather(
        review(a, claim()), review(b, claim()), return_exceptions=True
    )
    assert len([r for r in results if isinstance(r, dto.Receipt)]) == 1
    first, second = (a, b) if isinstance(results[0], dto.Receipt) else (b, a)
    first_receipt = next(r for r in results if isinstance(r, dto.Receipt))
    assert (
        await run(
            db,
            intake.receipt,
            first.actor_id,
            first_receipt.operation_id,
            role=intake.REVIEW,
        )
    ) == first_receipt
    assert not await run(
        db, intake.receipt, first.actor_id, first_receipt.operation_id, role=intake.OPS
    )
    transfer = dto.Review(
        action="transfer",
        revision=2,
        operation_id=uuid4(),
        target=second.actor_id,
        internal_note="handover",
    )
    assert (await review(first, transfer)).revision == 3
    decision = dto.Review(
        action="accept",
        revision=3,
        operation_id=uuid4(),
        public_reason="approved",
        internal_note="private reason",
    )
    with pytest.raises(AppException):
        await review(first, decision)
    assert (await review(second, decision)).revision == 4
    assert (await review(second, decision)).revision == 4
    assert len((await run(db, intake.desk, second, queue="decided")).items) == 1
    page = await run(db, intake.desk, ops, queue="accepted")
    assert page.items[0].internal_note is None
    personal = await run(db, intake.personal, user, AsyncMock(return_value="pending"))
    assert "private reason" not in personal.model_dump_json()
    assert personal.items[0].availability == "pending"
    assert not (await run(db, intake.personal, other, AsyncMock())).items
    async with db() as session:
        assert (
            await session.scalar(text("select count(*) from workbench_mcp_events"))
        ) == 4
        assert (
            await session.scalar(text("select count(*) from workbench_mcp_notices"))
        ) == 5
        assert not (
            await session.scalar(
                text("select count(*) from workbench_capability_assets")
            )
        )


async def test_shared_check_cannot_reactivate_a_stopped_service(empty_db, monkeypatch):
    db = empty_db
    user, a, _, ops, _ = await actors(db, monkeypatch)
    spec = reviewed()
    settings = SimpleNamespace(workbench_mcp_services=(spec,), env="test")
    directory = deployments.registry(settings)

    async def application():
        initial = await run(db, intake.submit, user, request())
        for revision, kw in enumerate(
            [
                dict(action="claim"),
                dict(action="accept", internal_note="ok", public_reason="reviewed"),
                dict(
                    action="link",
                    service_id=spec.service_id,
                    internal_note="verified",
                    service_revision=spec.revision,
                    service_basis=spec.fingerprint,
                ),
            ],
            start=1,
        ):
            staff = a if revision < 3 else ops
            cmd = dto.Review.model_validate(
                dict(revision=revision, operation_id=uuid4(), **kw)
            )
            await run(
                db,
                intake.review,
                staff,
                initial.request_id,
                cmd,
                service_by_id=directory.get,
                peer=AsyncMock(),
                check_staff=AsyncMock(return_value=staff),
            )
        return initial.request_id

    one, two = await application(), await application()

    async def change(target, action: dto.DeploymentAction = "check", previous=None):
        body = dto.Deployment(
            operation_id=uuid4(),
            service_id=spec.service_id,
            revision=spec.revision,
            basis=spec.fingerprint,
            action=action,
            request_revision=4,
            previous_attempt=previous,
        )
        return await run(
            db,
            deployments.change,
            ops,
            target,
            body,
            settings=settings,
            check_staff=AsyncMock(return_value=ops),
        )

    first, second = await asyncio.gather(change(one), change(two))
    assert first.attempt == second.attempt
    begun, release = asyncio.Event(), asyncio.Event()

    async def fetch(url, token, *, record_page):
        assert url == spec.url and token is None
        tools = [
            {"name": "one", "description": "record", "inputSchema": {"type": "object"}}
        ]
        await record_page(1, tools, None)
        begun.set()
        await release.wait()
        return tools

    remote = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(RemoteMcp, "discover", remote)
    process = asyncio.create_task(run(db, deployments.verify, settings, first))
    try:
        await asyncio.wait_for(begun.wait(), timeout=4)
        await run(db, deployments.verify, settings, second)
        await change(two, action="stop", previous=first.attempt)
    finally:
        release.set()
        await process
    [status] = await run(db, deployments.choices, settings)
    assert (
        status.status == "stopped"
        and status.public_status == "stale"
        and status.public_count is None
    )
    assert remote.await_count == 1
    assert (
        await run(
            db, deployments.availability, directory, user.actor_id, spec.service_id
        )
        == "stopped"
    )
    async with db() as s:
        assert (
            await s.scalar(text("select status from workbench_mcp_discoveries"))
            == "stale"
        )
        assert (
            await s.scalar(text("select count(*) from workbench_mcp_deployments")) == 1
        )


async def test_directory_and_dispatch_stop_with_same_service(db):
    from httpx import ASGITransport, AsyncClient
    from test_capabilities_db import OWNER, body, prepared, service
    from test_capability_routes_db import application
    from tool_invocation_support import request_call

    from app.domain.workbench.capabilities import (
        CapabilityError,
        ConnectionRenew,
    )
    from app.infrastructure.workbench.repository import WorkbenchRepository

    sid, account, key, token, remote = await prepared(db)
    remote.discover = AsyncMock(
        side_effect=AssertionError("Unexpected network request")
    )
    spec = body()
    root = "/api/workbench"
    picker = root + "/method-skill-center/installations/connection"
    add = root + "/method-skill-center/connections"
    async with AsyncClient(
        transport=ASGITransport(app=application(db, remote)),
        base_url="http://testserver",
    ) as http:
        selection = (
            await http.get(picker, params={"service_id": str(spec.service_id)})
        ).json()
        assert selection["services"][0]["accounts"][0]["id"] == account["id"]
        assert (await http.get(picker, params={"q": "other"})).json()["services"] == []
        invalid = body(str(uuid4())).model_dump(mode="json")
        for fields, status in [
            ({"service_revision": 2}, 409),
            ({"service_id": str(uuid4())}, 409),
            ({"url": account["detail"]["url"]}, 422),
        ]:
            assert (
                await http.post(add, json={**invalid, **fields})
            ).status_code == status
        async with db.begin() as session:
            await session.execute(
                text(
                    "UPDATE workbench_mcp_deployments SET status='stopped' WHERE service_id=:id"
                ),
                dict(id=spec.service_id),
            )
        assert (
            await http.get(picker, params={"service_id": str(spec.service_id)})
        ).json()["services"] == []
        assert (await http.post(add, json=invalid)).status_code == 409
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo, remote)
        assert (await repo.capability_asset(OWNER, account["id"]))[
            "status"
        ] == "disabled"
        assert (await repo.personal_resource_rows(OWNER))[0]["status"] == "disabled"
        with pytest.raises(CapabilityError):
            await confirm(svc, OWNER, account["id"], "resume", 1)
        with pytest.raises(CapabilityError):
            await svc.renew(
                OWNER,
                account["id"],
                ConnectionRenew(operation_id=uuid4(), token="new", revision=1),
            )
        with pytest.raises(CapabilityError):
            await request_call(svc, sid, token, key, {"to": "reader@example.test"})
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_capability_assets")
            )
            == 1
        )
        assert await session.scalar(text("SELECT count(*) FROM workbench_calls")) == 0
        disconnected = await confirm(svc, OWNER, account["id"], "disconnect", 1)
        assert disconnected.status == "disconnected"
    remote.discover.assert_not_awaited()
    assert not remote.calls
