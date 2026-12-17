"""The user center sees routing summaries only and cannot answer work."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import Response
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db
from test_workbench_pending_db import add

from app.application.dto.shared_preferences import identity_digest
from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
)
from app.infrastructure.models.auth import AuthUser
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.internal import center_owner
from app.interfaces.http.internal import center_pending as api


async def test_order_deadline_then_recent_and_scope(db):
    _, _, sid = await seed(db)
    _, _, other = await seed(db, owner=OTHER)
    async with db.begin() as s:
        repo = WorkbenchRepository(s)
        first, token = await add(repo, sid)
        second, _ = await add(repo, sid)
        due, _ = await add(repo, sid, expires=datetime.now(UTC) + timedelta(hours=2))
        expired, _ = await add(
            repo, sid, expires=datetime.now(UTC) - timedelta(hours=2)
        )
        foreign, _ = await add(repo, other)
        await s.execute(
            text(
                "update workbench_interactions set created_at=now()-interval '1 day' where id=:id"
            ),
            dict(id=first),
        )
        page = await api.pending(UUID(OWNER), s, after=None, limit=2)
        assert [str(i.item_id) for i in page.items] == [due, second]
        assert page.more
        for private in [
            token,
            "Reply here",
            sid,
            "session_id",
            "prompt",
            "subject",
            foreign,
            expired,
        ]:
            assert private not in page.model_dump_json()
        end = await api.pending(UUID(OWNER), s, after=UUID(second), limit=2)
        assert [str(i.item_id) for i in end.items] == [first] and not end.more
        route = await api.locate(UUID(due), UUID(OWNER), s)
        assert route.item == page.items[0] and str(route.session_id) == sid
        assert await api.pending(None, s, after=None, limit=2) == api.Page(
            items=[], more=False
        )
        for hidden in (expired, foreign, str(uuid4())):
            with pytest.raises(NotFoundError):
                await api.locate(UUID(hidden), UUID(OWNER), s)
        await s.execute(
            text("update workbench_interactions set audience='service' where id=:id"),
            dict(id=second),
        )
        with pytest.raises(ConcurrencyConflictError):
            await api.pending(UUID(OWNER), s, after=UUID(second), limit=2)
        with pytest.raises(NotFoundError):
            await api.locate(UUID(second), UUID(OWNER), s)
        assert (
            await s.scalar(
                text("select count(*) from workbench_commands where session_id=:s"),
                dict(s=sid),
            )
            == 0
        )


async def test_only_personal_exchange_from_user_center(db, monkeypatch):
    issuer = "https://identity.example.test"
    sub = "member"
    claims = dict(
        iss=issuer, sub=sub, azp="center", owner="members", tokenType="access-token"
    )
    provider = AsyncMock()
    provider.verify_access_token.return_value = claims
    settings = center_owner.get_settings().model_copy(
        update={
            "knowservice_user_audience": "center",
            "web_casdoor_client_id": "bench",
            "web_casdoor_organizations": "members",
        }
    )
    monkeypatch.setattr(center_owner, "_provider", lambda: provider)
    monkeypatch.setattr(center_owner, "get_settings", lambda: settings)
    async with db.begin() as s:
        response = Response()

        async def read(token="Bearer fixture", digest=identity_digest(issuer, sub)):
            return await center_owner.owner(response, s, token, digest)

        assert await read() is None
        assert "no-store" in response.headers["Cache-Control"]
        provider.verify_access_token.assert_awaited_once_with(
            "fixture", audience="bench"
        )
        user = AuthUser(
            id=uuid4(),
            issuer=issuer,
            subject=sub,
            surface="web",
            active=True,
            organization="members",
        )
        s.add(user)
        await s.flush()
        assert await read() == user
        assert center_owner.actor_id(user) == user.id
        with pytest.raises(UnauthorizedError):
            await read("")
        with pytest.raises(ForbiddenError):
            await read(digest="wrong")
        for key, value in [
            ("isDeleted", True),
            ("azp", "service"),
            ("owner", "staff"),
            ("tokenType", "id-token"),
        ]:
            provider.verify_access_token.return_value = {**claims, key: value}
            with pytest.raises(ForbiddenError):
                await read()
        provider.verify_access_token.return_value = claims
        user.active = False
        await s.flush()
        with pytest.raises(ForbiddenError):
            await read()
