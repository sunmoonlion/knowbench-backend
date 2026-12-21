"""Selection creates an immutable revision and remains separate from authority to execute."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from program_control_fixture import command_for, empty_workshop, withdraw
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_environment_checks_db import arrange, completed, poll_check, run
from test_environment_review_db import decide
from test_program_environment_requests_db import draft
from test_workbench_ledger_db import empty_db as empty_db

from app.application.dto.environment_review import Verify
from app.application.workbench import program_controls as controls
from app.application.workbench import program_environment_requests as env
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.environment_checks import EnvironmentAccess
from app.domain.workbench.errors import (
    Forbidden,
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_execution import (
    program_input,
    validate_program_environment,
)
from app.domain.workbench.registry_sources import (
    ProgramEnvironmentRequestCommand,
    SelectEnvironment,
    SourceRevision,
)
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.skill_executor import SkillExecutor


async def ready(db, monkeypatch):
    staff, ops, item, grant, cmd, executor = await arrange(db, monkeypatch)
    check = await run(db, ops, grant, executor, item, cmd)
    completed(executor, check.check_id, grant.image)
    await poll_check(db, executor)
    verified = await decide(
        db,
        staff,
        item.request_id,
        Verify(
            revision=4, operation_id=uuid4(), action="verify", check_id=check.check_id
        ),
    )
    async with db() as session:
        r = (
            (
                await session.execute(
                    text("""
            SELECT owner_actor_id,source_id,source_digest FROM workbench_program_environment_requests
            WHERE id=:id
        """),
                    dict(id=item.request_id),
                )
            )
            .mappings()
            .one()
        )
    access = EnvironmentAccess(
        actor_id=r.owner_actor_id,
        scope="cloud",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        fingerprint=grant.image.fingerprint(),
    )
    command = SelectEnvironment(
        operation_id=uuid4(),
        request_id=item.request_id,
        request_revision=verified.revision,
        version=1,
        digest=r.source_digest,
        source_id=r.source_id,
        latest_version=1,
        latest_digest=r.source_digest,
        fingerprint=access.fingerprint,
    )
    executor.offers.return_value = True
    executor.reset_mock()
    return r.owner_actor_id, command, access, executor, grant.image


async def select(db, owner, cmd, access, executor):
    async with db() as session:
        svc = SimpleNamespace(
            repo=WorkbenchRepository(session),
            program_access=[access],
            script_executor=executor,
        )
        return dict(await env.select(svc, owner, cmd))


async def test_compare_head_single_revision_and_recovery(empty_db, monkeypatch):
    db = empty_db
    owner, cmd, access, executor, image = await ready(db, monkeypatch)
    original = draft(dependencies=["My_Pkg==1"])
    other = draft("3.13").model_copy(update={"content": "print(2)"})
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = SimpleNamespace(
            repo=repo, program_access=[access], script_executor=executor
        )
        async with repo.transaction():
            await repo.register_direct_revision(owner, cmd.source_id, 2, other)
        prior = await env.get_for_revision(svc, owner, cmd.source_id, 1, cmd.digest)
        assert not prior["supported"] and prior["choice"].available
        assert set(prior["choice"].changed) == {"content", "environment"}
        assert prior["choice"].resolved.version == "3.12.7"
    with pytest.raises(StaleStateVersion):
        await select(db, owner, cmd, access, executor)
    current = cmd.model_copy(
        update={"latest_version": 2, "latest_digest": other.content_digest()}
    )
    a, b = await asyncio.gather(
        *(select(db, owner, current, access, executor) for _ in range(2))
    )
    assert a == b and a["version"] == 3 and a["digest"] == cmd.digest
    with pytest.raises(IdempotencyConflict):
        await select(db, owner, cmd, access, executor)
    with pytest.raises(StaleStateVersion):
        await select(
            db,
            owner,
            current.model_copy(update={"operation_id": uuid4()}),
            access,
            executor,
        )
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = SimpleNamespace(
            repo=repo, program_access=[access], script_executor=executor
        )
        async with repo.transaction():
            old = await repo.direct_revision(
                owner, cmd.source_id, 2, other.content_digest()
            )
            assert old["content"] == other.content
            revision = SourceRevision.from_row(
                await repo.direct_revision(owner, cmd.source_id, 3, cmd.digest)
            )
            assert revision.content == original.content
            assert (
                await env.get_for_revision(svc, owner, cmd.source_id, 3, cmd.digest)
            )["supported"]
            assert (
                await env.get_for_revision(svc, owner, cmd.source_id, 1, cmd.digest)
            )["choice"].selected_version == 3
            assert await env.pinned_image(svc, owner, owner, revision) == image
            unselected = await repo.source_metadata(owner, cmd.source_id, 1, cmd.digest)
            with pytest.raises(CapabilityError):
                await env.pinned_image(svc, owner, owner, unselected)
            with pytest.raises(CapabilityError):
                await env.pinned_image(svc, uuid4(), owner, revision)
            payload = program_input(revision, {"start": "2026-12-02"}, image)
            assert payload["environment"] == image.model_dump()
            with pytest.raises(ValueError):
                program_input(revision, {"start": "2026-12-02"})
            evidence = {
                "environment": {
                    **image.model_dump(),
                    "fingerprint": image.fingerprint(),
                }
            }
            validate_program_environment(evidence, revision, image)
            changed = image.model_copy(update={"image_digest": "sha256:" + "c" * 64})
            with pytest.raises(ValueError):
                validate_program_environment(evidence, revision, changed)
            svc.program_access = []
            with pytest.raises(CapabilityError):
                await env.pinned_image(svc, owner, owner, revision)
            assert not (
                await env.get_for_revision(svc, owner, cmd.source_id, 3, cmd.digest)
            )["supported"]
        with pytest.raises(StaleStateVersion):
            async with repo.transaction():
                await repo.register_direct_revision(owner, cmd.source_id, 3, original)
        with pytest.raises(StaleStateVersion):
            await env.submit(
                svc,
                owner,
                ProgramEnvironmentRequestCommand(
                    source_id=cmd.source_id,
                    version=3,
                    digest=cmd.digest,
                    operation_id=uuid4(),
                ),
            )
        async with repo.transaction():
            await repo.register_direct_revision(owner, cmd.source_id, 4, other)
        with pytest.raises(IntegrityError):
            async with repo.transaction():
                await session.execute(
                    text("DELETE FROM workbench_program_environment_selections")
                )
    executor.offers.reset_mock()
    assert await select(db, owner, current, access, executor) == a
    executor.offers.assert_not_awaited()
    executor.prepare.assert_not_awaited()
    executor.start.assert_not_awaited()


async def test_authority_and_revision_checked_again_after_provider_lookup(
    empty_db, monkeypatch
):
    db = empty_db
    owner, cmd, access, executor, _ = await ready(db, monkeypatch)
    with pytest.raises(ValidationError):
        SelectEnvironment.model_validate({**cmd.model_dump(), "image": {}})
    with pytest.raises(NotFound):
        await select(db, uuid4(), cmd, access, executor)
    for grant in [
        access.model_copy(update={"expires_at": datetime.now(UTC)}),
        access.model_copy(update={"actor_id": uuid4()}),
        access.model_copy(update={"fingerprint": "0" * 64}),
    ]:
        with pytest.raises(Forbidden):
            await select(db, owner, cmd, grant, executor)
    executor.offers.assert_not_awaited()
    executor.offers.return_value = False
    with pytest.raises(StaleStateVersion):
        await select(db, owner, cmd, access, executor)
    executor.offers.return_value = True
    for update in [
        {"fingerprint": "f" * 64},
        {"request_revision": 4},
        {"latest_digest": "sha256:" + "0" * 64},
    ]:
        with pytest.raises(StaleStateVersion):
            await select(db, owner, cmd.model_copy(update=update), access, executor)

    async def changed(image):
        async with db.begin() as session:
            await session.execute(
                text("""
                UPDATE workbench_program_environment_requests SET revision=revision+1,state='disabled'
                WHERE id=:id
            """),
                {"id": cmd.request_id},
            )
        return True

    executor.offers.side_effect = changed
    with pytest.raises(StaleStateVersion):
        await select(db, owner, cmd, access, executor)
    async with db() as session:
        assert not await session.scalar(
            text("SELECT count(*) FROM workbench_program_environment_selections")
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM workbench_registry_sources")
            )
            == 1
        )


async def test_resume_checks_current_access_and_rechecks_after_provider_lookup(
    empty_db, monkeypatch
):
    db = empty_db
    owner, cmd, access, executor, image = await ready(db, monkeypatch)
    selected = await select(db, owner, cmd, access, executor)
    executor.reset_mock()
    target = ProgramTarget(
        source_id=cmd.source_id, version=selected["version"], digest=cmd.digest
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = SimpleNamespace(repo=repo, program_access=[], script_executor=executor)
        await withdraw(repo, owner, cmd.source_id, cmd.version, cmd.digest)
        await controls.change(
            svc,
            owner,
            await command_for(repo, owner, target, "disable"),
            workshop=empty_workshop,
        )
        denied = await command_for(repo, owner, target, "resume")
        with pytest.raises(StaleStateVersion):
            await controls.change(svc, owner, denied, workshop=empty_workshop)
        executor.offers.assert_not_awaited()
        with pytest.raises(NotFound):
            await controls.receipt(repo, owner, denied.operation_id)

        async def revoke_before_commit(offered):
            assert offered == image
            svc.program_access.clear()
            return True

        svc.program_access = [access]
        executor.offers.side_effect = revoke_before_commit
        expired = await command_for(repo, owner, target, "resume")
        with pytest.raises(StaleStateVersion):
            await controls.change(svc, owner, expired, workshop=empty_workshop)
        with pytest.raises(NotFound):
            await controls.receipt(repo, owner, expired.operation_id)
        view = await controls.preview(repo, owner, target, workshop=empty_workshop)
        assert view.state == "disabled" and view.revision == 1

        svc.program_access = [access]
        executor.offers.side_effect = None
        restored = await controls.change(
            svc,
            owner,
            await command_for(repo, owner, target, "resume"),
            workshop=empty_workshop,
        )
        assert restored.state == "active" and restored.revision == 2
        await withdraw(repo, owner, target.source_id, target.version, target.digest)
        executor.offers.reset_mock()
        assert await select(db, owner, cmd, access, executor) == selected
        executor.offers.assert_not_awaited()
        assert (
            await controls.preview(repo, owner, target, workshop=empty_workshop)
        ).state == "withdrawn"
        executor.prepare.assert_not_awaited()
        executor.start.assert_not_awaited()


async def test_provider_cannot_silently_offer_another_revision():
    from app.domain.workbench.script_contract_generated import ProgramImage

    image = ProgramImage(
        runtime="python",
        version="3.13.0",
        dependencies=[],
        image_digest="sha256:" + "2" * 64,
    )

    def handler(request):
        assert request.method == "GET" and request.url.path.endswith(
            "/" + image.fingerprint()
        )
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={"fingerprint": "d" * 64})

    executor = SkillExecutor(
        "https://fixture.invalid", "test", transport=httpx.MockTransport(handler)
    )
    assert not await executor.offers(image)
