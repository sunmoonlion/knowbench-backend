"""Operational checks never receive a program, a real user identity, or a retry command."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from program_control_fixture import withdraw
from pydantic import ValidationError
from sqlalchemy import text
from test_environment_review_db import claim, decide, prepare, read, submit
from test_mcp_intake_db import actors, role
from test_workbench_ledger_db import empty_db as empty_db

from app.application.dto import environment_review as dto
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.workbench.environment_checks import (
    BuildDesk,
    executor_key,
    reconcile,
)
from app.domain.workbench.capabilities import ScriptNotProvisioned, digest
from app.domain.workbench.environment_checks import BuildGrant
from app.domain.workbench.environment_review import BASELINE, REVIEWER
from app.domain.workbench.execution_receipts import Delivery, ExecutionTarget
from app.domain.workbench.script_contract_generated import (
    SCRIPT_REVISION,
    ProgramImage,
    ScriptContainerMeter,
)
from app.domain.workbench.script_io import arguments_file, input_manifest
from app.infrastructure.workbench.environment_checks import EnvironmentChecks
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.skill_executor import usage_receipt


async def arrange(db, monkeypatch):
    user, _, _, ops, _ = await actors(db, monkeypatch)
    staff = role(REVIEWER)
    rid = (await submit(db, user.actor_id, ["My_Pkg==1"]))["request_id"]
    await decide(db, staff, rid, claim())
    await decide(db, staff, rid, prepare())
    request = (await read(db, staff, "page", queue="preparing")).items[0]
    image = ProgramImage(
        runtime="python",
        version="3.12.7",
        dependencies=["my-pkg==1"],
        image_digest="sha256:" + "a" * 64,
    )
    assert ops.actor_id
    grant = BuildGrant(
        scope="cloud",
        actor_id=ops.actor_id,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        base_revision=BASELINE.fingerprint(),
        requirements_digest=digest(request.environment.canonical_requirements()),
        image=image,
    )
    cmd = dto.Check(
        operation_id=uuid4(), action="check", revision=1, grant_digest=grant.key()
    )
    executor = AsyncMock(
        target=ExecutionTarget(
            endpoint="https://executor.invalid", revision=SCRIPT_REVISION
        )
    )
    executor.prepare.return_value = None
    return staff, ops, request, grant, cmd, executor


async def run(db, ops, grant, executor, request, cmd, current=None):
    async with db() as session:
        desk = BuildDesk(EnvironmentChecks(session), ops, [grant], executor)
        return await desk.check(
            request.preparation_id, cmd, current or AsyncMock(return_value=ops)
        )


async def poll_check(db, executor, *, claim_due=False):
    async with db() as session:
        repo = EnvironmentChecks(session)
        if claim_due:
            async with repo.transaction():
                await session.execute(
                    text(
                        "UPDATE workbench_environment_checks SET poll_after=now() WHERE completed_at IS NULL"
                    )
                )
            changed = AsyncMock(
                target=ExecutionTarget(
                    endpoint=executor.target.endpoint, revision="replacement"
                )
            )
            assert not await repo.due(executor_key(changed))
            check = await repo.due(executor_key(executor))
            await reconcile(repo, changed, check)
            assert not changed.mock_calls
            assert check and not await repo.due(executor_key(executor))
        else:
            async with repo.transaction():
                check = (
                    (
                        await session.execute(
                            text(
                                "SELECT * FROM workbench_environment_checks ORDER BY revision DESC LIMIT 1"
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
        await reconcile(repo, executor, check)
        return await repo.receipt(check.actor_id, check.operation_id)


def completed(executor, check_id, image, *, override=None):
    package = executor.start.await_args.args[2]
    assert package["files"][0]["path"] == "check.py" and len(package["files"]) == 1
    import base64
    import json

    params = json.loads(base64.b64decode(package["inputs"][0]["data_base64"]))
    assert list(params) == ["challenge"]
    artifact = arguments_file(
        {**params, "python": image.version, "isolated": True, **(override or {})}
    )
    artifact["path"] = "result.json"
    executor.status.side_effect = [
        Delivery(
            run_id=check_id,
            executor_digest=executor.target.key,
            state="finished",
            result=dict(
                exit_code=0,
                stdout="",
                stderr="",
                received_inputs=input_manifest(package["inputs"]),
                capture={"stdout": "complete", "stderr": "complete"},
                timed_out=False,
                artifacts=[artifact],
                environment={**image.model_dump(), "fingerprint": image.fingerprint()},
            ),
        ),
        Delivery(
            run_id=check_id,
            executor_digest=executor.target.key,
            state="finished",
            result={},
        ),
        Delivery(run_id=check_id, executor_digest=executor.target.key, state="absent"),
    ]
    now = datetime.now(UTC)
    executor.usage.return_value = usage_receipt(
        executor.target,
        check_id,
        ScriptContainerMeter(
            run_id=check_id,
            job_uid=uuid4(),
            pod_uid=uuid4(),
            container_id="fake",
            started_at=now,
            finished_at=now + timedelta(seconds=1),
        ),
    )


async def test_withdrawal_stops_only_its_request_during_a_shared_check(
    empty_db, monkeypatch
):
    db = empty_db
    staff, ops, request, grant, cmd, executor = await arrange(db, monkeypatch)
    other, *_ = await actors(db, monkeypatch)
    second = await submit(db, other.actor_id, ["my.pkg==1"])
    rid = second["request_id"]
    await decide(db, staff, rid, claim())
    await decide(db, staff, rid, prepare())
    receipt = await run(db, ops, grant, executor, request, cmd)
    pin = (other.actor_id, second["source_id"], 1, second["digest"])
    async with db() as session:
        await withdraw(WorkbenchRepository(session), *pin)
    completed(executor, receipt.check_id, grant.image)
    assert (await poll_check(db, executor, claim_due=True)).state == "passed"
    executor.start.assert_awaited_once()
    [item] = (await read(db, staff, "page", queue="verification")).items
    assert item.request_id == request.request_id
    assert item.result and item.result.check_id == receipt.check_id
    async with db() as session:
        _, stopped, active = await WorkbenchRepository(session).program_environment(
            *pin
        )
        assert not active and stopped and stopped["state"] == "stopped"
        assert stopped["request_id"] == rid and stopped["revision"] == 4


async def test_shared_proof_review_late_arrival_and_replay(empty_db, monkeypatch):
    db = empty_db
    staff, ops, request, grant, cmd, executor = await arrange(db, monkeypatch)
    other, *_ = await actors(db, monkeypatch)
    rid = (await submit(db, other.actor_id, ["my.pkg==1"]))["request_id"]
    await decide(db, staff, rid, claim())
    async with db() as session:
        desk = BuildDesk(EnvironmentChecks(session), ops, [grant], executor)
        items = await desk.page()
        assert len(items) == 1 and items[0].latest is None
        assert set(items[0].model_dump()) == {
            "image",
            "preparation_id",
            "environment",
            "latest",
            "expires_at",
            "grant_digest",
        }
    results = await asyncio.gather(
        *(run(db, ops, grant, executor, request, cmd) for _ in range(2))
    )
    receipt = results[0]
    assert results[1] == receipt and receipt.state == "checking"
    executor.prepare.assert_awaited_once()
    executor.start.assert_awaited_once()
    with pytest.raises(AppException, match="Request rejected") as conflict:
        await run(
            db,
            ops,
            grant,
            executor,
            request,
            cmd.model_copy(update={"operation_id": uuid4()}),
        )
    assert conflict.value.status_code == 409
    completed(executor, receipt.check_id, grant.image)
    finished, _ = await asyncio.gather(
        poll_check(db, executor, claim_due=True), decide(db, staff, rid, prepare())
    )
    assert finished.state == "passed" and finished.evidence["meter"]["run_id"] == str(
        receipt.check_id
    )
    assert (await run(db, ops, grant, executor, request, cmd)).state == "passed"
    executor.start.assert_awaited_once()
    third, *_ = await actors(db, monkeypatch)
    late = (await submit(db, third.actor_id, ["my-pkg==1"]))["request_id"]
    await decide(db, staff, late, claim())
    await decide(db, staff, late, prepare())
    items = (await read(db, staff, "page", queue="verification")).items
    assert {i.request_id for i in items} == {request.request_id, rid, late}
    assert all(
        i.result and i.result.check_id == receipt.check_id and "verify" in i.actions
        for i in items
    )
    assert items[-1].revision == 3
    for item in items:
        verify = dto.Verify(
            operation_id=uuid4(),
            action="verify",
            revision=item.revision,
            check_id=receipt.check_id,
        )
        with pytest.raises(AppException) as mismatch:
            await decide(
                db,
                staff,
                item.request_id,
                verify.model_copy(update={"check_id": uuid4()}),
            )
        assert mismatch.value.status_code == 409
        saved = await decide(db, staff, item.request_id, verify)
        assert saved == await decide(db, staff, item.request_id, verify)
    assert len((await read(db, staff, "page", queue="closed")).items) == 3


@pytest.mark.parametrize("lost", ["prepare", "start", "meter", "cleanup"])
async def test_unknown_never_starts_again(empty_db, monkeypatch, lost):
    db = empty_db
    _, ops, request, grant, cmd, executor = await arrange(db, monkeypatch)
    if lost in ("prepare", "start"):
        getattr(executor, lost).side_effect = TimeoutError()
    receipt = await run(db, ops, grant, executor, request, cmd)
    if lost in ("prepare", "start"):
        executor.status.return_value = Delivery(
            run_id=receipt.check_id, executor_digest=executor.target.key, state="absent"
        )
    else:
        completed(executor, receipt.check_id, grant.image)
        if lost == "meter":
            executor.usage.return_value = executor.usage.return_value.model_copy(
                update={"run_id": uuid4()}
            )
        else:
            executor.cancel.side_effect = TimeoutError()
            with pytest.raises(TimeoutError):
                await poll_check(db, executor)
            assert (
                await run(db, ops, grant, executor, request, cmd)
            ).state == "cleaning"
    saved = await poll_check(db, executor)
    assert saved.state == ("passed" if lost == "cleanup" else "checking")
    assert (
        await run(db, ops, grant, executor, request, cmd)
    ).check_id == receipt.check_id
    executor.prepare.assert_awaited_once()
    assert executor.start.await_count == int(lost != "prepare")
    assert executor.cancel.await_count == int(lost == "cleanup")


async def test_grant_scope_conflict_and_revoke_before_delivery(empty_db, monkeypatch):
    db = empty_db
    staff, ops, request, grant, cmd, executor = await arrange(db, monkeypatch)
    with pytest.raises(ValidationError):
        dto.Check.model_validate({**cmd.model_dump(), "image": grant.image})
    with pytest.raises(ForbiddenError):
        await run(db, staff, grant, executor, request, cmd)
    async with db() as session:
        repo = EnvironmentChecks(session)
        for update in [
            {"actor_id": uuid4()},
            {"expires_at": datetime.now(UTC)},
            {"base_revision": "b" * 64},
            {"image": grant.image.model_copy(update={"version": "3.13.1"})},
            {"image": grant.image.model_copy(update={"dependencies": []})},
            {"requirements_digest": "c" * 64},
        ]:
            bad = grant.model_copy(update=update)
            assert not await BuildDesk(repo, ops, [bad], executor).page()
            with pytest.raises((NotFoundError, ForbiddenError)):
                await run(
                    db,
                    ops,
                    bad,
                    executor,
                    request,
                    cmd.model_copy(update={"grant_digest": bad.key()}),
                )
    executor.prepare.assert_not_awaited()
    with pytest.raises(ForbiddenError):
        await run(
            db,
            ops,
            grant,
            executor,
            request,
            cmd,
            AsyncMock(side_effect=[ops, ops, staff]),
        )
    executor.prepare.assert_awaited_once()
    executor.start.assert_not_awaited()
    assert (await run(db, ops, grant, executor, request, cmd)).state == "checking"
    with pytest.raises(AppException) as conflict:
        await run(
            db, ops, grant, executor, request, cmd.model_copy(update={"revision": 2})
        )
    assert conflict.value.code == "operation_mismatch"
    async with db() as session:
        other = ops.model_copy(update={"actor_id": uuid4()})
        with pytest.raises(NotFoundError):
            await BuildDesk(EnvironmentChecks(session), other, [], executor).receipt(
                cmd.operation_id
            )


async def test_definite_failure_requires_new_decision_and_no_result_leaks(
    empty_db, monkeypatch
):
    db = empty_db
    staff, ops, request, grant, cmd, executor = await arrange(db, monkeypatch)
    executor.prepare.side_effect = ScriptNotProvisioned(
        "environment_unavailable_before_creation", "not in catalog"
    )
    failed = await run(db, ops, grant, executor, request, cmd)
    assert (
        failed.state == "failed"
        and failed.reason == "environment_unavailable_before_creation"
    )
    executor.prepare.side_effect = None
    with pytest.raises(AppException):
        await run(
            db,
            ops,
            grant,
            executor,
            request,
            cmd.model_copy(update={"operation_id": uuid4()}),
        )
    for index, (override, reason) in enumerate(
        [
            ({"isolated": 1}, "isolation_failed"),
            ({"challenge": "unrelated"}, "entry_failed"),
            ({}, "environment_mismatch"),
        ],
        start=2,
    ):
        issued = cmd.model_copy(update={"operation_id": uuid4(), "revision": index})
        receipt = await run(db, ops, grant, executor, request, issued)
        image = (
            grant.image
            if override
            else grant.image.model_copy(update={"version": "3.12.8"})
        )
        completed(executor, receipt.check_id, image, override=override)
        row = await poll_check(db, executor)
        assert row.reason == reason and row.state == "failed"
        assert (await read(db, staff, "page", queue="preparing")).items[
            0
        ].result is None
        assert not (await read(db, staff, "page", queue="verification")).items


@pytest.mark.parametrize("phase", ["prepare", "start"])
async def test_check_defect_preserves_original_operation_for_lookup(
    empty_db, monkeypatch, phase
):
    _, ops, request, grant, cmd, executor = await arrange(empty_db, monkeypatch)
    getattr(executor, phase).side_effect = RuntimeError("adapter defect")
    with pytest.raises(RuntimeError, match="adapter defect"):
        await run(empty_db, ops, grant, executor, request, cmd)
    async with empty_db() as session:
        saved = await BuildDesk(
            EnvironmentChecks(session), ops, [grant], executor
        ).receipt(cmd.operation_id)
    assert saved.state == "checking" and saved.preparation_id == request.preparation_id
    assert str(saved.check_id) == executor.prepare.await_args.args[1]
    executor.prepare.assert_awaited_once()
    assert executor.start.await_count == int(phase == "start")
