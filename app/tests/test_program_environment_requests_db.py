"""PostgreSQL tests for revision-bound, idempotent environment requests."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from program_control_fixture import withdraw
from program_draft_fixture import decision, fields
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
from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.domain.workbench.registry_sources import (
    ProgramContract,
    ProgramEnvironmentRequestCommand,
    SourceDraft,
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
            command = ProgramEnvironmentRequestCommand(
                operation_id=uuid4(),
                source_id=source_id,
                version=1,
                digest=draft().content_digest(),
            )
            svc = SimpleNamespace(repo=repo)
            first = await submit(svc, OWNER, command)
            retry = await submit(svc, OWNER, command)
            second_operation = await submit(
                svc, OWNER, command.model_copy(update={"operation_id": uuid4()})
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
            with pytest.raises(NotFound):
                await repo.program_environment(OTHER, source_id, 1, command.digest)


@pytest.mark.asyncio
async def test_operation_id_cannot_be_reused_for_another_program_revision(db):
    first_id, second_id, operation_id = uuid4(), uuid4(), uuid4()
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            first_draft, second_draft = draft(), draft("3.11", ["example==1.0"])
            await repo.register_direct_revision(OWNER, first_id, 1, first_draft)
            await repo.register_direct_revision(OWNER, second_id, 1, second_draft)
            svc = SimpleNamespace(repo=repo)

            def command(key, form):
                return ProgramEnvironmentRequestCommand(
                    operation_id=operation_id,
                    source_id=key,
                    version=1,
                    digest=form.content_digest(),
                )

            await submit(svc, OWNER, command(first_id, first_draft))
            with pytest.raises(IdempotencyConflict):
                await submit(svc, OWNER, command(second_id, second_draft))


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
            return await submit(
                SimpleNamespace(repo=repo),
                OWNER,
                ProgramEnvironmentRequestCommand(
                    operation_id=operation_id,
                    source_id=source_id,
                    version=1,
                    digest=program.content_digest(),
                ),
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
        path = f"{base}/program-drafts/{uuid4()}"
        edit = await client.put(
            path,
            json=dict(revision=0, origin=None, fields=fields(program)),
            headers=headers,
        )
        assert edit.status_code == 200
        saved = await client.post(
            path + "/decisions", json=decision(edit.json()), headers=headers
        )
        assert saved.status_code == 200, saved.text
        source_id = saved.json()["saved"]["source_id"]

        def reject_source_read(*_args, **_kwargs):
            pytest.fail("Environment operations must never fetch program source")

        monkeypatch.setattr(WorkbenchRepository, "direct_revision", reject_source_read)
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


@pytest.mark.asyncio
async def test_progress_is_lock_free_but_submission_holds_the_revision(db):
    key = uuid4()
    form = draft()
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, key, 1, form)

        async def free_to_withdraw():
            async with db() as concurrent:
                return await concurrent.scalar(
                    text("""
                    SELECT true FROM workbench_registry_sources
                    WHERE owner_actor_id=:owner AND source_id=:key AND version=1
                    FOR UPDATE SKIP LOCKED
                """),
                    dict(owner=OWNER, key=key),
                )

        async with repo.transaction():
            required, request, active = await repo.program_environment(
                OWNER, key, 1, form.content_digest()
            )
            assert (
                active
                and required == form.program_contract.environment
                and request is None
            )
            assert await free_to_withdraw() is True
            await repo.program_environment(
                OWNER, key, 1, form.content_digest(), for_submission=True
            )
            assert await free_to_withdraw() is None
        assert await free_to_withdraw() is True


@pytest.mark.asyncio
async def test_bad_source_digest_or_withdrawal_cannot_create_a_request(db):
    form = draft()
    async with db() as session:
        repo = WorkbenchRepository(session)
        for withdrawn in [True, False]:
            key = uuid4()
            async with repo.transaction():
                await repo.register_direct_revision(OWNER, key, 1, form)
                if withdrawn:
                    await withdraw(repo, OWNER, key, 1, form.content_digest())
                else:
                    await session.execute(
                        text("""
                        UPDATE workbench_registry_sources SET content='changed'
                        WHERE owner_actor_id=:owner AND source_id=:key
                    """),
                        dict(owner=OWNER, key=key),
                    )
            with pytest.raises(NotFound):
                await submit(
                    SimpleNamespace(repo=repo),
                    OWNER,
                    ProgramEnvironmentRequestCommand(
                        source_id=key,
                        version=1,
                        digest=form.content_digest(),
                        operation_id=uuid4(),
                    ),
                )
            assert not await session.scalar(
                text("""
                SELECT 1 FROM workbench_program_environment_requests WHERE source_id=:key
            """),
                dict(key=key),
            )


async def test_withdrawal_holds_environment_decision_before_rechecking_impact(
    db, monkeypatch
):
    from app.application.workbench import program_controls as controls

    key = uuid4()
    form = draft()
    command = ProgramEnvironmentRequestCommand(
        operation_id=uuid4(), source_id=key, version=1, digest=form.content_digest()
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, key, 1, form)
            await submit(SimpleNamespace(repo=repo), OWNER, command)

        async def available():
            async with db() as other:
                return await other.scalar(
                    text("""
                 SELECT true FROM workbench_program_environment_requests
                 WHERE owner_actor_id=:owner AND source_id=:key FOR UPDATE SKIP LOCKED
                """),
                    dict(owner=OWNER, key=key),
                )

        assert await available() is True
        original = controls.review_version
        observed = []

        async def inspect(*args, lock=False, inventory=None):
            if lock:
                observed.append(await available())
            return await original(*args, lock=lock, inventory=inventory)

        monkeypatch.setattr(controls, "review_version", inspect)
        await withdraw(repo, OWNER, key, 1, command.digest)
        assert observed == [None]
