"""Decisions on immutable environment requests, without access to program content."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from program_control_fixture import withdraw
from sqlalchemy import text
from test_mcp_intake_db import actors, role
from test_program_environment_requests_db import draft
from test_workbench_ledger_db import empty_db as empty_db

from app.application.dto import environment_review as dto
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.workbench import program_environment_requests
from app.application.workbench.environment_review import EnvironmentDesk
from app.domain.workbench.environment_review import MANAGER, REVIEWER
from app.domain.workbench.errors import NotFound
from app.domain.workbench.registry_sources import ProgramEnvironmentRequestCommand
from app.infrastructure.external.relationship import independent
from app.infrastructure.workbench.environment_review import EnvironmentReviews
from app.infrastructure.workbench.repository import WorkbenchRepository


async def submit(db, owner, dependencies=None):
    form = draft(dependencies=dependencies)
    source = uuid4()
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(owner, source, 1, form)
        return await program_environment_requests.submit(
            SimpleNamespace(repo=repo),
            owner,
            ProgramEnvironmentRequestCommand(
                source_id=source,
                version=1,
                digest=form.content_digest(),
                operation_id=uuid4(),
            ),
        )


async def read(db, staff, method, *args, **kwargs):
    async with db() as session:
        desk = EnvironmentDesk(EnvironmentReviews(session), staff, independent)
        return await getattr(desk, method)(*args, **kwargs)


async def decide(db, staff, request, body, *, peer=None, current=None):
    return await read(
        db,
        staff,
        "decide",
        request,
        body,
        peer=peer or AsyncMock(),
        current=current or AsyncMock(return_value=staff),
    )


def claim():
    return dto.Claim(operation_id=uuid4(), action="claim", revision=1)


def prepare(revision=2):
    return dto.Prepare(operation_id=uuid4(), action="prepare", revision=revision)


async def test_competing_claims_and_scoped_receipts(empty_db, monkeypatch):
    db = empty_db
    user, _, _, ops, _ = await actors(db, monkeypatch)
    people = [role(REVIEWER), role(REVIEWER)]
    request = await submit(db, user.actor_id)
    rid = request["request_id"]
    for denied in (
        ops,
        role("knowbench.runtime"),
        role("knowbench.integration"),
        user,
        role(REVIEWER).model_copy(update={"roles": (REVIEWER, MANAGER)}),
    ):
        with pytest.raises(ForbiddenError):
            await read(db, denied, "page", queue="pending")
    manager = role(MANAGER)
    assert not (await read(db, manager, "page", queue="pending")).items
    with pytest.raises(ForbiddenError):
        await decide(db, manager, rid, claim())
    commands = [claim(), claim()]
    results = await asyncio.gather(
        *(
            decide(db, person, rid, cmd)
            for person, cmd in zip(people, commands, strict=True)
        ),
        return_exceptions=True,
    )
    winner = next(i for i, r in enumerate(results) if isinstance(r, dto.Receipt))
    conflict = results[1 - winner]
    assert isinstance(conflict, AppException) and conflict.status_code == 409
    staff, cmd = people[winner], commands[winner]
    assert await decide(db, staff, rid, cmd) == results[winner]
    assert await read(db, staff, "receipt", cmd.operation_id) == results[winner]
    assert not (await read(db, people[1 - winner], "page", queue="pending")).items
    for stranger in (
        people[1 - winner],
        staff.model_copy(update={"roles": (MANAGER,)}),
    ):
        with pytest.raises(NotFoundError):
            await read(db, stranger, "receipt", cmd.operation_id)
    with pytest.raises(AppException) as exc:
        await decide(
            db,
            staff,
            rid,
            prepare().model_copy(update={"operation_id": cmd.operation_id}),
        )
    assert exc.value.code == "operation_mismatch"
    async with db() as session:
        assert (
            await session.scalar(
                text("SELECT COUNT(*) FROM workbench_environment_decisions")
            )
            == 1
        )


async def test_transfer_rechecks_both_jobs_and_preserves_owner_reason(
    empty_db, monkeypatch
):
    db = empty_db
    user, *_ = await actors(db, monkeypatch)
    staff, manager, target = role(REVIEWER), role(MANAGER), role(REVIEWER)
    request = await submit(db, user.actor_id)
    rid = request["request_id"]
    await decide(db, staff, rid, claim())
    viewed = await read(db, manager, "page", queue="pending")
    assert viewed.items[0].actions == ["transfer"]
    with pytest.raises(ForbiddenError):
        await decide(db, manager, rid, prepare())
    assert target.actor_id is not None
    transfer = dto.Transfer(
        action="transfer", target=target.actor_id, operation_id=uuid4(), revision=2
    )
    for recipient in (user.actor_id, staff.actor_id, manager.actor_id):
        with pytest.raises(ForbiddenError):
            await decide(
                db, manager, rid, transfer.model_copy(update={"target": recipient})
            )
    revoked = AsyncMock(side_effect=[target, ForbiddenError()])
    with pytest.raises(ForbiddenError):
        await decide(db, manager, rid, transfer, peer=revoked)
    assert (
        await decide(db, manager, rid, transfer, peer=AsyncMock(return_value=target))
    ).revision == 3
    with pytest.raises(AppException) as exc:
        await decide(db, staff, rid, prepare())
    assert exc.value.status_code == 409
    with pytest.raises(ForbiddenError):
        await decide(db, staff, rid, prepare(3))
    reason = "No isolated build for this version. Consider Python 3.13."
    decline = dto.Decline(
        action="decline", public_reason=reason, revision=3, operation_id=uuid4()
    )
    await decide(db, target, rid, decline)
    item = (await read(db, target, "page", queue="closed")).items[0]
    assert (
        item.public_reason == reason
        and item.state == "unavailable"
        and not item.actions
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        _, value, active = await repo.program_environment(
            user.actor_id, request["source_id"], 1, request["digest"]
        )
        assert active
        assert (
            value is not None
            and value["revision"] == 4
            and value["public_reason"] == reason
        )
        assert "reviewer" not in value and "preparation_id" not in value
        with pytest.raises(NotFound):
            await repo.program_environment(
                uuid4(), request["source_id"], 1, request["digest"]
            )


async def test_canonical_preparation_concurrency_and_rollback(empty_db, monkeypatch):
    db = empty_db
    first, *_ = await actors(db, monkeypatch)
    second, *_ = await actors(db, monkeypatch)
    staff = role(REVIEWER)
    ids = []
    for owner, pins in [
        (first, ["Foo_Bar==1.0", "demo==2"]),
        (second, ["demo==2", "foo.bar==1.0"]),
        (second, ["demo==2", "foo-bar==1.1"]),
    ]:
        rid = (await submit(db, owner.actor_id, pins))["request_id"]
        ids.append(rid)
        await decide(db, staff, rid, claim())
    with pytest.raises(ForbiddenError):
        await decide(
            db, staff, ids[0], prepare(), current=AsyncMock(return_value=role(MANAGER))
        )
    async with db() as session:
        assert not await session.scalar(
            text("SELECT count(*) FROM workbench_environment_preparations")
        )
    results = await asyncio.gather(*(decide(db, staff, rid, prepare()) for rid in ids))
    assert all(r.revision == 3 for r in results)
    page = await read(db, staff, "page", queue="preparing")
    jobs = {i.request_id: i.preparation_id for i in page.items}
    assert jobs[ids[0]] and jobs[ids[0]] == jobs[ids[1]] != jobs[ids[2]]
    assert all(i.actions == ["transfer"] for i in page.items)
    async with db() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_environment_preparations")
            )
            == 2
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_environment_decisions")
            )
            == 6
        )


async def test_filtered_queue_never_returns_conflicted_or_withdrawn_sources(
    empty_db, monkeypatch
):
    db = empty_db
    owner, *_, check = await actors(db, monkeypatch)
    staff = role(REVIEWER)
    requests = [await submit(db, owner.actor_id, ["A_B==1"]) for _ in range(3)]
    hidden = requests[0]["request_id"]
    for verdict in ("unknown", "same"):
        check.return_value.result = verdict
        with pytest.raises(ForbiddenError):
            await decide(db, staff, hidden, claim())
        assert not (await read(db, staff, "page", queue="pending")).items

    async def inspect(proof):
        check.return_value.result = "same" if proof.issue == hidden else "different"
        return check.return_value

    check.side_effect = inspect
    first = await read(db, staff, "page", queue="pending", search="a_b", limit=1)
    assert first.cursor and first.cursor.request_id == requests[1]["request_id"]
    assert first.items[0].actions == ["claim"]
    for private in [
        str(hidden),
        str(owner.actor_id),
        "print(",
        "date-diff",
        "purpose",
        "content",
        "owner_actor_id",
        "digest",
    ]:
        assert private not in first.model_dump_json()
    second = await read(
        db, staff, "page", queue="pending", cursor=first.cursor, limit=1
    )
    assert not second.cursor and second.items[0].request_id == requests[2]["request_id"]
    assert not (
        await read(
            db, staff, "page", queue="pending", until=first.items[0].submitted_at
        )
    ).items
    assert not (
        await read(
            db,
            staff,
            "page",
            queue="pending",
            since=second.items[0].submitted_at + timedelta(seconds=1),
        )
    ).items
    request = requests[1]
    async with db() as session:
        await withdraw(
            WorkbenchRepository(session),
            owner.actor_id,
            request["source_id"],
            request["version"],
            request["digest"],
        )
    with pytest.raises(NotFoundError):
        await decide(db, staff, first.items[0].request_id, claim())


@pytest.mark.parametrize("reason", ["", "  ", "a\x00b", "x" * 1001])
def test_invalid_public_reason(reason):
    with pytest.raises(ValueError):
        dto.Decline(
            action="decline", operation_id=uuid4(), revision=2, public_reason=reason
        )


async def test_revocation_in_final_http_check_rolls_back_then_releases_only_open_cases(
    empty_db, monkeypatch
):
    from types import SimpleNamespace

    from httpx import ASGITransport, AsyncClient
    from test_auth_routes_security import FakeAuthService, session

    from app.domain.security.staff_policy import VERSION
    from app.infrastructure.storage.postgres import get_db_session
    from app.interfaces.http.admin import review_sessions
    from app.interfaces.http.middleware import auth
    from app.main import app, settings

    db = empty_db
    user, *_ = await actors(db, monkeypatch)
    staff = role(REVIEWER)
    other = role(REVIEWER)
    pending, preparing, closed = [
        (await submit(db, user.actor_id))["request_id"] for _ in range(3)
    ]
    for item in (pending, preparing, closed):
        await decide(db, staff, item, claim())
    await decide(db, staff, preparing, prepare())
    await decide(
        db,
        staff,
        closed,
        dto.Decline(
            action="decline",
            revision=2,
            public_reason="Unavailable",
            operation_id=uuid4(),
        ),
    )
    job = (await read(db, staff, "page", queue="preparing")).items[0].preparation_id
    login = session("admin").model_copy(
        update={"principal": staff, "selected_job": REVIEWER, "staff_version": VERSION}
    )
    sid = "reviewer"
    directory = FakeAuthService({sid: login})
    monkeypatch.setattr(
        auth, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    monkeypatch.setattr(auth, "admin_auth_service", directory)
    monkeypatch.setattr(review_sessions, "admin_auth_service", directory)
    monkeypatch.setattr(
        auth, "directory_staff", AsyncMock(return_value=(REVIEWER, "knowbench.runtime"))
    )
    monkeypatch.setattr(
        review_sessions, "live_staff", AsyncMock(return_value=("knowbench.runtime",))
    )

    async def database():
        async with db() as connection:
            yield connection

    monkeypatch.setitem(app.dependency_overrides, get_db_session, database)
    profile = settings.browser_profile("admin")
    url = f"/api/admin/v1/program-environments/{pending}/review"
    body = prepare().model_dump(mode="json")
    headers = {"Origin": profile.frontend_origins[0], "X-CSRF-Token": login.csrf_token}
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as client:
        client.cookies.set(profile.session_cookie_name, sid)
        assert (await client.post(url, json=body)).status_code == 403
        for extra in (
            {"actor_id": str(staff.actor_id)},
            {"action": "transfer"},
            {"action": "deploy"},
            {"revision": True},
        ):
            assert (
                await client.post(url, json={**body, **extra}, headers=headers)
            ).status_code == 422
        result = await asyncio.wait_for(
            client.post(url, json=body, headers=headers), timeout=5
        )
        assert (
            result.status_code == 403 and result.json()["code"] == "assignment_revoked"
        )
    await auth.release_unassigned(staff.actor_id, ("knowbench.runtime",))
    async with db() as connection:
        assert (
            await connection.scalar(
                text("SELECT COUNT(*) FROM workbench_environment_releases")
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("SELECT COUNT(*) FROM workbench_environment_decisions")
            )
            == 5
        )
    first = (await read(db, other, "page", queue="pending")).items[0]
    assert (
        first.request_id == pending
        and first.revision == 3
        and first.actions == ["claim"]
    )
    waiting = (await read(db, other, "page", queue="preparing")).items[0]
    assert waiting.actions == ["claim"] and waiting.preparation_id == job
    await decide(
        db, other, preparing, claim().model_copy(update={"revision": waiting.revision})
    )
    retained = (await read(db, other, "page", queue="preparing")).items[0]
    assert retained.mine and retained.preparation_id == job
    assert (await read(db, staff, "page", queue="closed")).items[0].request_id == closed
