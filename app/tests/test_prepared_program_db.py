"""Exercise the exact selected image in both registered-program callers."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_environment_checks_db import run
from test_environment_restrictions_db import restrict
from test_environment_review_db import claim, decide, prepare, read
from test_formal_execution_db import approve, settle, status
from test_formal_script_execution_db import (
    RecordedExecutor,
    collect_script,
    script_setup,
)
from test_mcp_intake_db import actors, role
from test_registry_source_tasks_db import confirm
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.dto import environment_review as dto
from app.application.workbench import program_environment_requests as env
from app.application.workbench import program_interventions
from app.application.workbench.environment_checks import reconcile
from app.application.workbench.program_trials import history
from app.application.workbench.source_tasks import drive_script, preview
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.environment_checks import BuildGrant, EnvironmentAccess
from app.domain.workbench.environment_review import BASELINE, REVIEWER
from app.domain.workbench.errors import NotFound
from app.domain.workbench.registry_sources import (
    ProgramEnvironment,
    ProgramEnvironmentRequestCommand,
    SelectEnvironment,
)
from app.domain.workbench.script_contract_generated import ProgramImage
from app.domain.workbench.source_tasks import TrialSample
from app.infrastructure.workbench import issue_programs
from app.infrastructure.workbench.environment_checks import EnvironmentChecks
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_formal_trial_rejects_a_dependency_before_environment_selection(db):
    async def unselected(source_id, program):
        contract = program.program_contract.model_copy(
            update={
                "environment": ProgramEnvironment(
                    runtime="python", version="3.13.0", dependencies=["idna==3.11"]
                )
            }
        )
        async with db() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                await repo.register_direct_revision(
                    OWNER,
                    source_id,
                    1,
                    program.model_copy(update={"program_contract": contract}),
                )
        return 1, ()

    with pytest.raises(CapabilityError, match="program environment"):
        await script_setup(db, prepare_program=unselected)
    async with db() as session:
        assert await session.scalar(text("SELECT count(*) FROM workbench_calls")) == 0
        assert (
            await session.scalar(text("SELECT count(*) FROM workbench_test_runs")) == 0
        )


@pytest.mark.skipif(
    not (
        os.getenv("SCRIPT_TEST_PROVISIONER_URL") and os.getenv("SCRIPT_TEST_IMAGE_IDNA")
    ),
    reason="requires an isolated provisioner with the pinned idna program image",
)
async def test_real_container_selected_revision(db, monkeypatch):
    executor = RecordedExecutor()
    image = ProgramImage(
        runtime="python",
        version="3.13.0",
        dependencies=["idna==3.11"],
        image_digest=os.environ["SCRIPT_TEST_IMAGE_IDNA"],
    )
    expires = datetime.now(UTC) + timedelta(hours=1)
    access = EnvironmentAccess(
        actor_id=UUID(OWNER),
        scope="cloud",
        fingerprint=image.fingerprint(),
        expires_at=expires,
    )

    async def register(source_id, program):
        _, _, _, ops, _ = await actors(db, monkeypatch)
        assert ops.actor_id
        staff = role(REVIEWER)
        requirements = ProgramEnvironment.model_validate(
            image.model_dump(exclude={"image_digest"})
        )
        form = program.model_copy(
            update={
                "content": "import idna\nassert idna.__version__=='3.11'\n"
                + program.content,
                "program_contract": program.program_contract.model_copy(
                    update={"environment": requirements}
                ),
            }
        )
        command = ProgramEnvironmentRequestCommand(
            operation_id=uuid4(),
            source_id=source_id,
            version=1,
            digest=form.content_digest(),
        )
        async with db() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                await session.execute(
                    text(
                        "UPDATE auth_user SET active=true, surface='web', organization='sunmoonai' WHERE id=:actor"
                    ),
                    {"actor": OWNER},
                )
                await repo.register_direct_revision(OWNER, source_id, 1, form)
            request = await env.submit(SimpleNamespace(repo=repo), OWNER, command)
        rid = request["request_id"]
        await decide(db, staff, rid, claim())
        await decide(db, staff, rid, prepare())
        grant = BuildGrant(
            actor_id=ops.actor_id,
            scope="cloud",
            base_revision=BASELINE.fingerprint(),
            requirements_digest=digest(requirements.canonical_requirements()),
            expires_at=expires,
            image=image,
        )
        check = dto.Check(
            operation_id=uuid4(), action="check", revision=1, grant_digest=grant.key()
        )
        async with db() as session:
            entry = await WorkbenchRepository(session).accepted_environment(
                OWNER, source_id, 1
            )
            assert entry is None
        [item] = (await read(db, staff, "page", queue="preparing")).items
        issued = await run(db, ops, grant, executor, item, check)
        async with asyncio.timeout(60):
            while True:
                async with db() as session:
                    checks = EnvironmentChecks(session)
                    async with checks.transaction():
                        row = await checks.receipt(ops.actor_id, check.operation_id)
                    if row.completed_at:
                        assert row.state == "passed"
                        break
                    await reconcile(checks, executor, row)
                await asyncio.sleep(0.25)
        verified = await decide(
            db,
            staff,
            rid,
            dto.Verify(
                operation_id=uuid4(),
                action="verify",
                revision=4,
                check_id=issued.check_id,
            ),
        )
        async with db() as session:
            svc = SimpleNamespace(
                repo=WorkbenchRepository(session),
                program_access=[access],
                script_executor=executor,
            )
            chosen = await env.select(
                svc,
                OWNER,
                SelectEnvironment(
                    **command.model_dump(exclude={"operation_id"}),
                    operation_id=uuid4(),
                    request_id=rid,
                    request_revision=verified.revision,
                    latest_version=1,
                    latest_digest=command.digest,
                    fingerprint=image.fingerprint(),
                ),
            )
        return chosen["version"], (access,)

    req, factory, conductor, _ = await script_setup(
        db, executor, prepare_program=register
    )
    source = req.draft.source
    assert source and source.version == "2"
    await conductor.advance(str(req.run_id))
    action = await status(db, req, factory)
    await approve(db, req, factory, action)
    await collect_script(db, factory)
    await settle(conductor, req)
    assert (await status(db, req, factory))["status"] == "passed"
    _, _, sid = await seed(db, kind="expert", root="/home/u/research/prepared")
    body = TrialSample.model_validate(
        dict(
            source_id=source.source,
            version=2,
            digest=source.digest,
            arguments={"to": "example"},
            trial_id=uuid4(),
        )
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        svc.program_access = ()
        with pytest.raises(CapabilityError):
            await preview(svc, OWNER, body)
        svc.program_access = (access,)
        tid = await confirm(svc, sid, body)
        await drive_script(svc, tid)
    await collect_script(db, factory)
    async with db() as session:
        repo = WorkbenchRepository(session)
        await drive_script(factory(repo), tid)
        assert (await repo.get_task(tid))["state"] == "SUCCEEDED"
        artifact = await repo.get_artifact(
            task_id=tid, name="registry-result", version=1
        )
        assert artifact and artifact["content"] == {"receipt": "example"}
        receipt = await history(repo, OWNER, body, trial_id=body.trial_id)
        assert receipt and receipt.state == "succeeded"
        assert receipt.actual == artifact["content"]
        assert receipt.requested_python == image.version
        assert receipt.verified_environment
        assert receipt.verified_environment.model_dump() == {
            "version": image.version,
            "fingerprint": image.fingerprint(),
        }
        [attempt] = await repo.list_attempts(tid)
        observed = await issue_programs.observe_program(
            session, OWNER, tid, attempt["id"]
        )
        assert observed and observed.image == image
        assert (
            observed.receipt.version == 2 and observed.receipt.python == image.version
        )
        report = SimpleNamespace(
            task_id=tid,
            owner_id=OWNER,
            closed_at=None,
            facts={
                "program_scope": observed.scope,
                "execution": {"program": observed.receipt.model_dump(mode="json")},
            },
        )
        settings = SimpleNamespace(workbench_program_access=(access,))
        monkeypatch.setattr(issue_programs, "get_settings", lambda: settings)
        check = await issue_programs.check_reported_program(session, report)
        assert check and check.access == "eligible"
        settings.workbench_program_access = ()
        revoked = await issue_programs.check_reported_program(session, report)
        assert revoked and revoked.access == "environment"
        assert revoked.receipt == observed.receipt
    next_sample = body.model_copy(update={"trial_id": uuid4()})
    await restrict(db, image, 0, 1)
    async with db() as session:
        repo = WorkbenchRepository(session)
        assert await history(repo, OWNER, body, trial_id=body.trial_id) == receipt
        # Suspending the environment disables this revision even for a valid grant.
        with pytest.raises(NotFound):
            await preview(factory(repo), OWNER, next_sample)
        current = await issue_programs.check_reported_program(session, report)
        assert current and current.access == "environment_suspended"
        shown = SimpleNamespace(fingerprint=image.fingerprint(), versions=1)
        assert (
            await program_interventions._check_bindings(repo, observed, shown) == image
        )
    await restrict(db, image, 1, 1)
    async with db() as session:
        repo = WorkbenchRepository(session)
        offer = await preview(factory(repo), OWNER, next_sample)
        assert offer.trial_id == next_sample.trial_id
        assert await history(repo, OWNER, body, trial_id=body.trial_id) == receipt
        after = await issue_programs.check_reported_program(session, report)
        assert (
            after
            and after.access == "environment"
            and after.receipt == observed.receipt
        )
    assert len(set(executor.calls)) == len(executor.calls) == 3
