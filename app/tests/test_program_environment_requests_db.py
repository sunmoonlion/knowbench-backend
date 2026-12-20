"""PostgreSQL tests for revision-bound, idempotent environment requests."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_auth_routes_security import FakeAuthService, session
from test_capabilities_db import service
from test_formal_method_use_routes_db import application
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.application.workbench.program_environment_requests import submit
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.registry_sources import (
    ProgramContract,
    ProgramEnvironmentRequestCommand,
    SourceDraft,
    SourceRevision,
)
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware import auth


def draft(version="3.12", dependencies=None):
    return SourceDraft(
        kind="script",
        name="date-diff.py",
        content="print(1)\n",
        program_contract=ProgramContract.model_validate(
            {
                "purpose": "Calculate a fixed date difference",
                "input_schema": {
                    "type": "object",
                    "properties": {"start": {"type": "string"}},
                    "required": ["start"],
                    "additionalProperties": False,
                },
                "output_schema": {
                    "type": "object",
                    "properties": {"days": {"type": "integer"}},
                    "required": ["days"],
                    "additionalProperties": False,
                },
                "entrypoint": {"kind": "script_file", "path": "date-diff.py"},
                "environment": {
                    "runtime": "python",
                    "version": version,
                    "dependencies": dependencies or [],
                },
            }
        ),
    )


@pytest.mark.asyncio
async def test_program_contract_cannot_change_under_a_pinned_digest(db):
    source_id = uuid4()
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, source_id, 1, draft())
        with pytest.raises(IntegrityError, match="Register a new revision"):
            async with repo.transaction():
                await session.execute(
                    text("""
                        UPDATE workbench_registry_sources SET program_contract = NULL
                        WHERE owner_actor_id = :owner AND source_id = :source AND version = 1
                    """),
                    {"owner": OWNER, "source": source_id},
                )
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, source_id, 2, draft("3.13"))
            row = await repo.direct_revision(
                OWNER, source_id, 1, draft().content_digest()
            )
            assert row["program_contract"]["environment"]["version"] == "3.12"


@pytest.mark.asyncio
async def test_request_is_revision_bound_private_and_idempotent(db):
    source_id = uuid4()
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, source_id, 1, draft())
            source = SourceRevision.from_row(
                await repo.direct_revision(
                    OWNER,
                    source_id,
                    1,
                    draft().content_digest(),
                )
            )
            assert source.program_contract is not None
            command = ProgramEnvironmentRequestCommand(
                operation_id=uuid4(),
                source_id=source_id,
                version=1,
                digest=source.digest,
            )
            first = await repo.submit_program_environment_request(
                OWNER,
                command.operation_id,
                source,
            )
            retry = await repo.submit_program_environment_request(
                OWNER,
                command.operation_id,
                source,
            )
            second_operation = await repo.submit_program_environment_request(
                OWNER,
                uuid4(),
                source,
            )
            assert (
                first is not None and retry is not None and second_operation is not None
            )
            assert first["request_id"] == retry["request_id"]
            assert first["request_id"] == second_operation["request_id"]
            assert first["state"] == "pending"
            assert first["environment"] == {
                "runtime": "python",
                "version": "3.12",
                "dependencies": [],
            }
            assert (
                await repo.program_environment_request_for_revision(
                    OTHER, source_id, 1, source.digest
                )
                is None
            )


@pytest.mark.asyncio
async def test_operation_id_cannot_be_reused_for_another_program_revision(db):
    first_id, second_id, operation_id = uuid4(), uuid4(), uuid4()
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            first_draft, second_draft = draft(), draft("3.11", ["example==1.0"])
            await repo.register_direct_revision(OWNER, first_id, 1, first_draft)
            await repo.register_direct_revision(OWNER, second_id, 1, second_draft)
            first = SourceRevision.from_row(
                await repo.direct_revision(
                    OWNER, first_id, 1, first_draft.content_digest()
                )
            )
            second = SourceRevision.from_row(
                await repo.direct_revision(
                    OWNER, second_id, 1, second_draft.content_digest()
                )
            )
            assert first.program_contract is not None
            assert second.program_contract is not None
            await repo.submit_program_environment_request(
                OWNER,
                operation_id,
                first,
            )
            with pytest.raises(IdempotencyConflict):
                await repo.submit_program_environment_request(
                    OWNER,
                    operation_id,
                    second,
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("same_operation", [True, False])
async def test_concurrent_duplicate_submissions_create_one_request(db, same_operation):
    source_id, operation_id = uuid4(), uuid4()
    program = draft("3.12", ["example==1.0"])
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, source_id, 1, program)

    async def submit_once(operation_id):
        async with db() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                source = SourceRevision.from_row(
                    await repo.direct_revision(
                        OWNER, source_id, 1, program.content_digest()
                    )
                )
                assert source.program_contract is not None
                return await repo.submit_program_environment_request(
                    OWNER,
                    operation_id,
                    source,
                )

    first, second = await asyncio.gather(
        submit_once(operation_id),
        submit_once(operation_id if same_operation else uuid4()),
    )
    assert first is not None and second is not None
    assert first["request_id"] == second["request_id"]
    assert first["state"] == second["state"] == "pending"


@pytest.mark.asyncio
async def test_submit_refuses_an_environment_already_provided_by_the_executor(db):
    source_id = uuid4()
    current_draft = draft("3.13")
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, source_id, 1, current_draft)
        command = ProgramEnvironmentRequestCommand(
            operation_id=uuid4(),
            source_id=source_id,
            version=1,
            digest=current_draft.content_digest(),
        )
        with pytest.raises(CapabilityError):
            await submit(SimpleNamespace(repo=repo), OWNER, command)


@pytest.mark.asyncio
async def test_http_submit_and_recheck_stay_with_the_source_owner(db, monkeypatch):
    app = application(db, service)
    del app.dependency_overrides[auth.get_web_current_user]
    browser = session("web", "profile:read").model_copy(
        update={"principal": principal(OWNER)}
    )
    other = browser.model_copy(update={"principal": principal(OTHER)})
    monkeypatch.setattr(
        auth,
        "web_auth_service",
        FakeAuthService({"owner-session": browser, "other-session": other}),
    )
    base = "/api/workbench/method-skill-center"
    source_id = uuid4()
    program = draft("3.12")
    source_digest = program.content_digest()
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as client:
        client.cookies.set(auth._web_profile.session_cookie_name, "owner-session")
        headers = {
            "X-CSRF-Token": browser.csrf_token,
            "Origin": next(iter(auth._web_profile.frontend_origins)),
        }
        saved = await client.put(
            f"{base}/sources/{source_id}/1",
            json=program.model_dump(mode="json"),
            headers=headers,
        )
        assert saved.status_code == 200, saved.text
        body = {
            "operation_id": str(uuid4()),
            "source_id": str(source_id),
            "version": 1,
            "digest": source_digest,
        }
        path = f"{base}/environment-requests"
        first = await client.post(path, json=body, headers=headers)
        retry = await client.post(path, json=body, headers=headers)
        assert first.status_code == retry.status_code == 200
        assert first.json() == retry.json()
        assert first.json()["environment"] == {
            "runtime": "python",
            "version": "3.12",
            "dependencies": [],
        }
        assert "content" not in first.json()
        status = await client.get(
            f"{base}/sources/{source_id}/1/environment-request",
            params={"digest": source_digest},
        )
        assert status.status_code == 200
        assert status.json()["supported"] is False
        assert status.json()["request"]["request_id"] == first.json()["request_id"]
        client.cookies.set(auth._web_profile.session_cookie_name, "other-session")
        query = f"{base}/sources/{source_id}/1/environment-request"
        hidden = await client.get(query, params={"digest": source_digest})
        assert hidden.status_code == 404
