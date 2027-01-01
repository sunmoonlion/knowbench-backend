import base64
import hashlib
import json
import os
from decimal import Decimal
from functools import partial
from uuid import UUID, uuid4

import pytest
from model_connection_fixture import register_model
from program_control_fixture import withdraw
from test_formal_script_execution_db import TARIFF, Executor
from test_instruction_requests_db import PRICES, ROUTE
from test_program_contracts import program_contract
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.instruction_requests import InstructionRequests
from app.application.workbench.ledger import Ledger
from app.application.workbench.program_trials import evidence, history
from app.application.workbench.source_tasks import drive_script, preview, submit
from app.bootstrap.workbench import capability_service
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.domain.workbench.registry_sources import SourceDraft
from app.domain.workbench.source_tasks import TrialApproval, TrialSample
from app.infrastructure.workbench.repository import WorkbenchRepository


async def setup(
    db,
    kind,
    script="print(1)",
    *,
    contract=None,
    arguments=None,
    executor=None,
    tariff=TARIFF,
):
    _, sandbox, sid = await seed(db, kind="expert")
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            if kind == "instruction":
                await register_model(
                    repo,
                    owner_actor_id=OWNER,
                    provider=ROUTE.provider,
                    model_names=[ROUTE.model],
                    sandbox_id=sandbox,
                    base_url=ROUTE.base_url,
                )
                from instruction_history_fixture import instruction_row

                source = await instruction_row(
                    repo, OWNER, uuid4(), 1, "摘要", "把本次参数概括为一句话。"
                )
            else:
                draft = SourceDraft(
                    kind="script",
                    name="run.py",
                    content=script,
                    program_contract=contract
                    or program_contract(
                        {"to": {"type": "string"}},
                        {"receipt": {"type": "string"}},
                        entry="run.py",
                    ),
                )
                source = await repo.register_direct_revision(OWNER, uuid4(), 1, draft)
    request = TrialSample(
        source_id=source["source_id"],
        version=1,
        digest=source["digest"],
        arguments=arguments if arguments is not None else {"to": "office"},
        trial_id=uuid4(),
    )
    executor = executor or Executor()
    quoted = tariff.model_copy(update={"provisioner_url": executor.url})

    def service(repo):
        svc = capability_service(repo)
        svc.script_executor = executor
        svc.operations.script_tariff = quoted
        svc.instruction_service = partial(
            InstructionRequests.for_account,
            routes=(ROUTE,),
            provider=ROUTE.provider,
            model=ROUTE.model,
            prices=PRICES,
            default_url="",
        )
        return svc

    return sid, request, service, executor


async def confirm(svc, sid, req, *, operation="source-task-01"):
    from app.application.workbench.source_tasks import resolve
    from app.domain.workbench.source_tasks import SourceTask

    source = await resolve(svc.repo, OWNER, req)
    if source.kind == "instruction":
        with pytest.raises(CapabilityError, match="Only an active program"):
            await preview(svc, OWNER, req)
        # A previously accepted task remains identifiable by its original receipt.
        session = await svc.repo.get_session(str(sid), owner_actor_id=OWNER)
        assert svc.instruction_service is not None
        model = await svc.instruction_service(svc.formal_sources, OWNER)
        snap = SourceTask(
            owner=UUID(str(OWNER)),
            session_id=sid,
            source=source,
            arguments=req.arguments,
            budget_limit=Decimal(1),
            quote=await model.account_quote(OWNER, session, "CNY"),
        )
        from instruction_history_fixture import accepted_source

        return await accepted_source(svc.repo, snap, operation)
    offer = await preview(svc, OWNER, req)
    body = TrialApproval(**req.model_dump(), basis=offer.basis)
    tid = await submit(svc, OWNER, body)
    assert await submit(svc, OWNER, body) == tid
    with pytest.raises(IdempotencyConflict):
        await submit(
            svc, OWNER, body.model_copy(update={"arguments": {"to": "another"}})
        )
    return tid


async def script_evidence(repo, tid):
    task = await repo.get_task(tid, owner_actor_id=OWNER)
    [attempt] = await repo.list_attempts(tid)
    entry, _ = await evidence(repo, OWNER, task, attempt)
    assert (
        entry.path == "program" and entry.reported_model is None and entry.calls is None
    )
    return entry


async def test_registration_replay_requires_original_decision_and_json_types(db):
    from program_draft_fixture import fields

    from app.application.workbench import program_drafts as editor
    from app.domain.workbench.errors import StaleStateVersion
    from app.domain.workbench.program_drafts import DraftDecision, DraftEdit

    def draft(choice):
        return SourceDraft(
            kind="script",
            name="choice.py",
            content="pass",
            program_contract=program_contract({"choice": {"const": choice}}),
        )

    await seed(db, kind="expert")
    key = uuid4()
    async with db() as session:
        repo = WorkbenchRepository(session)

        def edit(value):
            return DraftEdit.model_validate(
                dict(origin=None, revision=0, fields=fields(draft(value)))
            )

        row = await editor.write(repo, OWNER, key, edit(True))
        assert await editor.write(repo, OWNER, key, edit(True)) == row
        with pytest.raises(StaleStateVersion):
            await editor.write(repo, OWNER, key, edit(1))
        cmd = DraftDecision(
            operation_id=uuid4(),
            revision=row.revision,
            stamp=row.stamp,
            action="register",
        )
        receipt = await editor.decide(capability_service(repo), OWNER, key, cmd)
        assert receipt.saved
        source = receipt.saved.source_id
        for value in (1, True):
            with pytest.raises(StaleStateVersion):
                async with repo.transaction():
                    await repo.register_direct_revision(OWNER, source, 1, draft(value))
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, source, 2, draft(1))
        assert await editor.decide(capability_service(repo), OWNER, key, cmd) == receipt


async def test_script_uses_confirmed_version_and_recovers_receipt(db, monkeypatch):
    from unittest.mock import AsyncMock

    sid, req, service, executor = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        read = AsyncMock(wraps=repo.direct_revision)
        monkeypatch.setattr(repo, "direct_revision", read)
        with pytest.raises(NotFound):
            await preview(svc, str(uuid4()), req)
        from app.domain.workbench.source_tasks import SourceTask, digest

        tid = await confirm(svc, sid, req)
        active = await repo.get_task(tid)
        invalid_inputs = req.model_copy(update={"arguments": {"to": 12}})
        with pytest.raises(CapabilityError, match="input contract"):
            await preview(svc, OWNER, invalid_inputs)
        archived = {**active["pack_snapshot"], "review_rounds": 2}
        with pytest.raises(CapabilityError, match="Invalid registered source task"):
            SourceTask.load(
                {
                    **active,
                    "pack_snapshot": archived,
                    "pack_digest": digest(archived),
                    "owner_actor_id": OWNER,
                    "session_id": active["session_id"],
                }
            )
        read.assert_not_awaited()
        async with repo.transaction():
            await repo.register_direct_revision(
                OWNER,
                req.source_id,
                2,
                SourceDraft(
                    kind="script",
                    name="run.py",
                    content="print(2)",
                    program_contract=program_contract(
                        {"to": {"type": "string"}},
                        {"receipt": {"type": "string"}},
                        entry="run.py",
                    ),
                ),
            )
        frames = []

        async def prepare(owner, run, body):
            frames.append(body)

        executor.prepare = prepare
        await drive_script(svc, tid)
        read.assert_awaited_once()
    async with db() as session:
        repo = WorkbenchRepository(session)
        read = AsyncMock(wraps=repo.direct_revision)
        monkeypatch.setattr(repo, "direct_revision", read)
        svc = service(repo)
        await drive_script(svc, tid)
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)
        read.assert_not_awaited()
        task = await repo.get_task(tid)
        assert task["state"] == "SUCCEEDED", task.get("reason")
        assert len(executor.calls) == len(frames) == 1
        assert len(frames[0]["files"]) == 1
        assert base64.b64decode(frames[0]["files"][0]["data_base64"]) == b"print(1)"
        assert task["budget"]["used"] == "0.040000"
        artifact = await repo.get_artifact(
            task_id=tid, name="registry-result", version=1
        )
        assert artifact is not None
        assert artifact["content"] == {"receipt": "office"}
        record = await script_evidence(repo, tid)
        assert record.operation_status == "succeeded"
        assert record.ledger_amount == "0.040000" and record.ledger_currency == "CNY"
        assert not any(
            value in record.model_dump_json()
            for value in (
                "office",
                "print(1)",
                str(req.source_id),
                str(executor.calls[0]),
            )
        )
        assert len(executor.calls) == 1
    import json

    from httpx import ASGITransport, AsyncClient
    from test_formal_method_use_routes_db import application

    async with AsyncClient(
        transport=ASGITransport(app=application(db, service)),
        base_url="http://testserver",
    ) as web:
        response = await web.get(
            f"/api/workbench/capability-calls/{executor.calls[0]}/artifacts/0"
        )
        assert response.status_code == 200
        assert json.loads(response.content) == {"receipt": "office"}


@pytest.mark.parametrize(
    "defect,reason",
    [
        ("missing_output", "missing"),
        ("wrong_environment", "environment"),
        ("bad_version", "environment"),
        ("timeout", "timeout"),
        ("exit", "exit"),
        ("format", "format"),
        ("schema", "schema"),
        ("encoding", "encoding"),
        ("artifact_error", "incomplete"),
        ("wrong_entry", "entry"),
    ],
)
async def test_invalid_program_result_fails_the_call_before_publication(
    db, defect, reason
):
    sid, req, service, executor = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        [cid] = executor.calls
        result = executor.receipts[cid]["result"]
        if defect == "missing_output":
            result["artifacts"] = []
        elif defect == "wrong_environment":
            result["environment"]["fingerprint"] = "0" * 64
        elif defect == "bad_version":
            result["environment"]["version"] = "3.13.invalid"
        elif defect == "timeout":
            result.update(exit_code=-9, timed_out=True)
        elif defect == "exit":
            result.update(exit_code=7)
        elif defect == "artifact_error":
            result.update(artifact_error="private diagnostic")
        elif defect == "wrong_entry":
            result.update(invocation_fingerprint="a" * 64)
        else:
            raw = {
                "encoding": b'{"receipt":"\xff"}',
                "format": b"not json",
                "schema": b'{"wrong":5}',
            }[defect]
            result["artifacts"][0].update(
                data_base64=base64.b64encode(raw).decode(),
                sha256=hashlib.sha256(raw).hexdigest(),
            )
        result["stderr"] = "private diagnostic"
        result["capture"]["stderr"] = "truncated"
        await svc.delivery.reconcile_scripts()
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)
        call = await repo.capability_call(OWNER, cid)
        assert call["status"] == "failed"
        assert "artifacts" not in call["detail"]["result"]
        receipt = await history(repo, OWNER, req, trial_id=req.trial_id)
        assert receipt is not None
        assert receipt.failure == reason and receipt.actual is None
        assert "private diagnostic" not in str(call["detail"]["result"])
        if reason == "environment":
            assert receipt.verified_environment is None
        else:
            assert receipt.verified_environment is not None
            assert receipt.verified_environment.version == "3.13.14"
            assert (
                receipt.verified_environment.fingerprint
                == result["environment"]["fingerprint"]
            )
            assert receipt.exit_code == result["exit_code"]
            assert receipt.capture and receipt.capture.stderr == "truncated"
        assert receipt.comparison in ("none", "unavailable")
        assert (await repo.get_task(tid))["state"] == "FAILED"
        evidence = await script_evidence(repo, tid)
        assert evidence.operation_status == "failed"
        assert evidence.ledger_amount == "0.040000"
        assert executor.calls == [cid]


async def test_date_difference_direct_task_validates_contract_and_keeps_v1(db):
    import json

    from test_program_contracts import DATE_DIFFERENCE_PROGRAM, date_difference_contract

    sid, req, service, executor = await setup(
        db,
        "script",
        DATE_DIFFERENCE_PROGRAM,
        contract=date_difference_contract(),
        arguments={"start_date": "2026-12-01", "end_date": "2026-12-20"},
    )
    frames = []

    async def capture(owner, run, body):
        frames.append(body)

    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        async with repo.transaction():
            await repo.register_direct_revision(
                OWNER,
                req.source_id,
                2,
                SourceDraft(
                    kind="script",
                    name="date_difference.py",
                    content="raise RuntimeError('must remain on v1')",
                    program_contract=date_difference_contract(),
                ),
            )
        executor.prepare = capture
        executor.start = capture
        await drive_script(svc, tid)

    assert len(frames) == 2  # prepare and start each receive the same pinned frame
    assert frames[0] == frames[1]
    assert frames[0]["path"] == "date_difference.py"
    assert frames[0]["files"][0]["path"] == "date_difference.py"
    assert (
        base64.b64decode(frames[0]["files"][0]["data_base64"]).decode()
        == DATE_DIFFERENCE_PROGRAM
    )
    assert json.loads(base64.b64decode(frames[0]["inputs"][0]["data_base64"])) == {
        "start_date": "2026-12-01",
        "end_date": "2026-12-20",
    }


@pytest.mark.parametrize("change", ["intact", "withdrawn", "cancelled"])
async def test_retired_instruction_cannot_open_or_authorize_a_model_turn(db, change):
    sid, req, service, _ = await setup(db, "instruction")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        ledger = Ledger(repo)
        await ledger.transition(tid, "VALIDATING")
        await ledger.transition(tid, "QUEUED")
        assert svc.instruction_service is not None
        model = await svc.instruction_service(svc.formal_sources, OWNER)
        if change == "withdrawn":
            from sqlalchemy import text

            async with repo.transaction():
                await repo.session.execute(
                    text(
                        "UPDATE workbench_registry_sources SET withdrawn_at=now() WHERE owner_actor_id=:owner AND source_id=:source"
                    ),
                    {"owner": OWNER, "source": req.source_id},
                )
        elif change == "cancelled":
            await ledger.request_cancel(tid, control="runtime", owner_actor_id=OWNER)
        task = await repo.get_task(tid)
        with pytest.raises(CapabilityError, match="instruction origin"):
            await model.authority(OWNER, task, "registry-source")
        with pytest.raises(CapabilityError, match="instruction origin"):
            await model.open(OWNER, tid, caller="registry-source", managed=True)
        assert not await repo.list_attempts(tid)
        assert Decimal((await repo.get_task(tid))["budget"]["reserved"]) == 0


async def test_retired_instruction_cannot_be_admitted_as_a_program(db):
    from app.application.workbench.source_tasks import resolve
    from app.domain.workbench.models import HandoverRequest
    from app.domain.workbench.source_tasks import SourceTask

    sid, req, service, executor = await setup(db, "instruction")
    async with db() as session:
        repo = WorkbenchRepository(session)
        source = await resolve(repo, OWNER, req)
        snapshot = SourceTask(
            owner=UUID(str(OWNER)),
            session_id=sid,
            source=source,
            arguments=req.arguments,
            budget_limit=Decimal(1),
            quote={"currency": "CNY"},
        )
        request = HandoverRequest(
            idempotency_key="retired-instruction",
            session_id=str(sid),
            profile_id="registry-source",
            original_input=snapshot.approved_input(),
            budget_limit=Decimal(1),
        )
        for candidate in (None, snapshot):
            with pytest.raises(CapabilityError, match="approved program"):
                await Ledger(repo).handover(
                    request, owner_actor_id=OWNER, snapshot=candidate
                )
        with pytest.raises(CapabilityError, match="Only an active program"):
            await preview(service(repo), OWNER, req)
        assert (await repo.get_session(str(sid)))["active_task_id"] is None
        assert not executor.calls


async def test_retired_instruction_rejects_redelivery_and_keeps_history(db):
    from contextlib import asynccontextmanager

    from test_instruction_runner_db import drive, stack

    from app.application.workbench.resource_history import detail

    async def source_case(db):
        sid, req, service, _ = await setup(db, "instruction")

        @asynccontextmanager
        async def host():
            async with db() as session:
                svc = service(WorkbenchRepository(session))
                assert svc.instruction_service is not None
                yield await svc.instruction_service(svc.formal_sources, OWNER)

        async with db() as session:
            repo = WorkbenchRepository(session)
            tid = await confirm(service(repo), sid, req)
            async with repo.transaction():
                from instruction_history_fixture import instruction_row

                await instruction_row(repo, OWNER, req.source_id, 2, "摘要", "新版")
            [cred] = await repo.list_credentials(OWNER)
        return host, tid, {"id": str(cred["id"])}, {}

    s = await stack(db, setup_case=source_case)
    s.runner.capabilities = capability_service
    s.units.ready = True
    await drive(s)
    async with s.host() as model:
        done = await model.repo.get_task(s.task)
        assert done["state"] == "REJECTED"
        assert not await model.repo.list_attempts(s.task)
        evidence = await detail(model.repo, OWNER, s.task)
        assert evidence.status == "blocked" and evidence.resource == "skill"
        assert done["pack_snapshot"]["source"]["version"] == 1
    await s.runner.handle(
        dict(
            kind="task.drive",
            session_id=s.session,
            sandbox_id=s.sandbox,
            agent_target="knowbench.default",
            payload={"task_id": s.task, "control_revision": done["control_revision"]},
        )
    )
    assert s.task not in s.runner.driving
    assert not s.turns and not s.provider_requests and not s.units.ops


async def test_web_approval_and_changed_authority_between_prepare_and_input(db):
    from httpx import ASGITransport, AsyncClient
    from test_formal_method_use_routes_db import application

    from app.domain.workbench.states import TaskState

    sid, req, service, executor = await setup(db, "script")
    app = application(db, service)
    old = f"/api/workbench/sessions/{sid}/method-skill-center/source-tasks"
    path = "/api/workbench/method-skill-center/program-trials"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as web:
        form = req.model_dump(mode="json")
        for route in (old, old + "/preview"):
            assert (await web.post(route, json=form)).status_code in (404, 405)
        quote = await web.post(path + "/review", json=form)
        assert quote.status_code == 200, quote.text
        body = {
            **form,
            "basis": quote.json()["basis"],
        }
        mismatch = await web.post(path, json={**body, "arguments": {"to": "different"}})
        assert mismatch.status_code >= 400
        made = await web.post(path, json=body)
        assert made.status_code == 200, made.text
        tid = made.json()["task_id"]

        async def cancel_before_input(owner, run, body):
            async with db() as session:
                await Ledger(WorkbenchRepository(session)).request_cancel(
                    tid, control="runtime", owner_actor_id=owner
                )

        executor.prepare = cancel_before_input
        async with db() as session:
            repo = WorkbenchRepository(session)
            await drive_script(service(repo), tid)
            assert executor.calls == []
            assert (await repo.get_task(tid))["state"] == TaskState.CANCELLED
            assert (await repo.get_task(tid))["active_attempt_id"] is None or (
                await repo.list_attempts(tid)
            )[0]["status"] == "CANCELLED"
            calls = await service(repo).actions.calls(
                OWNER, str((await repo.get_task(tid))["session_id"])
            )
            from app.domain.workbench.capability_contract import Call

            detail = Call.model_validate(calls[0]).detail
            assert detail.execution_kind == "registry_script"
            from app.domain.workbench.registry_sources import RegisteredSource

            assert isinstance(detail.source, RegisteredSource)
            assert detail.source.version == 1
            assert not {
                "approval_token",
                "tool",
                "arguments",
                "account_label",
                "purpose",
            }.intersection(detail.model_dump())
        events = await web.post(
            "/api/workbench/method-skill-center/usage/search", json={"task_id": tid}
        )
        assert events.status_code == 200, events.text
        assert events.json()["total"] >= 1
        [event] = events.json()["items"]
        assert event["record_id"] == str(calls[0]["id"]) and event["scene"] == "trial"
        evidence = (
            await web.get(
                "/api/workbench/method-skill-center/usage/" + event["record_id"]
            )
        ).json()
        assert evidence["evidence"] == req.digest and evidence["control"] == "CANCELLED"
        assert evidence["trial_id"] == str(req.trial_id)
        again = await web.post(path, json=body)
        assert (
            again.json()["task_id"] == tid
            and again.json()["trial_id"] == form["trial_id"]
        )


DATE_ENTRYPOINTS = ("file_script", "options", "file", "function", "stdin")


async def worker_sample(db, date_difference, *, executor=None, tariff=TARIFF):
    from test_formal_script_execution_db import SOURCE
    from test_program_contracts import DATE_DIFFERENCE_PROGRAM, date_difference_contract
    from test_program_entrypoints import DATE_ENTRIES, DATES, mapped_contract

    if date_difference:
        code, contract = DATE_DIFFERENCE_PROGRAM, date_difference_contract()
        if date_difference in DATE_ENTRIES:
            entry, code = DATE_ENTRIES[date_difference]
            contract = mapped_contract(entry)
        sid, req, service, executor = await setup(
            db,
            "script",
            code,
            contract=contract,
            arguments=DATES.copy(),
            executor=executor,
            tariff=tariff,
        )
        expected = {"days": 19}
    else:
        sid, req, service, executor = await setup(
            db, "script", SOURCE, executor=executor, tariff=tariff
        )
        expected = {"receipt": "office"}
    return sid, req, service, executor, expected


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_IMAGE_BASELINE"),
    reason="set SCRIPT_TEST_IMAGE_BASELINE to the isolated Python 3.13 image ID",
)
@pytest.mark.parametrize("date_difference", [None, *DATE_ENTRYPOINTS])
async def test_registered_source_executes_in_real_worker(db, date_difference):
    from script_worker_support import run_script_image
    from test_program_contracts import date_difference_contract

    sid, req, service, executor, expected = await worker_sample(db, date_difference)
    # The worker returns the actual artifact. Only provisioning and the four
    # seconds of test metering come from the adapter.

    async def run_image(owner, run, body):
        assert not executor.calls
        executor.calls.append(run)
        result = await run_script_image(body)
        assert result["exit_code"] == 0 and result["artifact_error"] is None
        [artifact] = result["artifacts"]
        assert artifact["path"] == "result.json"
        assert json.loads(base64.b64decode(artifact["data_base64"])) == expected
        executor.receipts[run] = {"state": "finished", "result": result}
        executor.record_meter(run)

    executor.start = run_image
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        if date_difference:
            async with repo.transaction():
                await repo.register_direct_revision(
                    OWNER,
                    req.source_id,
                    2,
                    SourceDraft(
                        kind="script",
                        name="日期差",
                        content="raise RuntimeError('must stay on approved v1')",
                        program_contract=date_difference_contract(),
                    ),
                )
        await drive_script(svc, tid)
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)
        assert (await repo.get_task(tid))["state"] == "SUCCEEDED"
        artifact = await repo.get_artifact(
            task_id=tid, name="registry-result", version=1
        )
        assert artifact is not None
        assert artifact["content"] == expected
        for _ in range(2):
            record = await script_evidence(repo, tid)
            assert record.operation_status == "succeeded"
            assert (
                record.ledger_currency == "CNY" and record.ledger_amount == "0.040000"
            )
            assert (
                "office" not in record.model_dump_json()
                and "result.json" not in record.model_dump_json()
            )
        assert len(executor.calls) == 1
        assert (
            sum(row["entry"] == "consume" for row in await repo.ledger_list(tid)) == 1
        )


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"),
    reason="requires an isolated script provisioner",
)
@pytest.mark.parametrize("entry", DATE_ENTRYPOINTS)
async def test_date_program_with_provisioner(db, entry):
    from test_formal_script_execution_db import (
        RecordedExecutor,
        check_script_charge,
        collect_script,
    )

    sid, req, factory, executor, expected = await worker_sample(
        db, entry, executor=RecordedExecutor()
    )

    async with db() as session:
        svc = factory(WorkbenchRepository(session))
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)

    await collect_script(db, factory)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        await drive_script(svc, tid)
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)
        assert (await repo.get_task(tid))["state"] == "SUCCEEDED"
        artifact = await repo.get_artifact(
            task_id=tid, name="registry-result", version=1
        )
        assert artifact is not None and artifact["content"] == expected
        [cid] = executor.calls
        entries = await repo.script_budget_entries(cid)
        charge = entries["consume"]
        check_script_charge(charge)
        usage = charge["script_evidence"]
        assert usage["meter"]["run_id"] == str(cid)
        assert str(charge["task_id"]) == str(tid)
        assert (
            entries["reserve"]["amount"]
            == charge["amount"] + entries["release"]["amount"]
        )
        assert (
            sum(row["entry"] == "consume" for row in await repo.ledger_list(tid)) == 1
        )
        record = await script_evidence(repo, tid)
        assert record.operation_status == "succeeded"
        assert record.ledger_currency == "CNY"
        assert record.ledger_amount is not None
        assert Decimal(record.ledger_amount) == charge["amount"]
        assert not any(
            value in record.model_dump_json()
            for value in ("result.json", "2026-12-01", "start_date")
        )
        assert (await executor.status(OWNER, cid)).state == "absent"
        print(
            f"{entry} {str(cid)[:8]} {usage['meter']['evidence_digest'][:8]} {usage['seconds']}s {charge['amount']} CNY"
        )


async def test_uncertain_script_is_never_resent_and_late_usage_settles_once(db):
    import asyncio

    from sqlalchemy import text

    sid, req, service, executor = await setup(db, "script")
    start = executor.start

    async def lost_ack(owner, run, body):
        await start(owner, run, body)
        raise OSError("response lost")

    executor.start = lost_ack
    async with db() as session:
        tid = await confirm(service(WorkbenchRepository(session)), sid, req)

    async def resume():
        async with db() as session:
            await drive_script(service(WorkbenchRepository(session)), tid)

    await asyncio.gather(resume(), resume())
    assert len(executor.calls) == 1
    cid = executor.calls[0]
    late_worker_receipt = executor.receipts.pop(cid)
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        async with repo.transaction():
            await session.execute(
                text(
                    "update workbench_calls set updated_at=now()-interval '3 minutes' where id=:id"
                ),
                {"id": cid},
            )
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)
        assert (await repo.get_task(tid))["state"] == "FAILED"
        assert (await repo.capability_call(OWNER, cid))["status"] == "unknown"
        pending = await script_evidence(repo, tid)
        assert pending.operation_status == "unknown" and pending.ledger_amount is None
        receipt = await history(repo, OWNER, req, trial_id=req.trial_id)
        assert receipt is not None
        assert (
            receipt.state == "unknown"
            and receipt.amount is None
            and not receipt.can_stop
        )
        async with repo.transaction():
            await withdraw(repo, OWNER, req.source_id, req.version, req.digest)
        executor.receipts[cid] = late_worker_receipt
        await svc.delivery.reconcile_scripts()
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)
        assert (await repo.get_task(tid))["budget"]["used"] == "0.040000"
        assert (await repo.get_task(tid))["state"] == "FAILED"
        observed = (await repo.capability_call(OWNER, cid))["status"]
        late = await script_evidence(repo, tid)
        assert late.operation_status == observed and late.ledger_amount == "0.040000"
        receipt = await history(repo, OWNER, req, trial_id=req.trial_id)
        assert receipt is not None
        assert (
            receipt.state == "unknown"
            and receipt.amount == "0.040000"
            and receipt.actual is None
        )
    assert executor.calls == [cid]


async def test_stop_outage_after_prepare_preserves_request_until_metered(db):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import text

    from app.application.workbench.cleanup_observation import snapshot
    from app.domain.workbench.script_contract_generated import ScriptContainerMeter

    sid, req, service, executor = await setup(db, "script")
    stops, releases = [], []

    async def prepare(owner, run, body):
        executor.receipts[run] = {"state": "running"}
        async with db() as other:
            await Ledger(WorkbenchRepository(other)).request_cancel(
                tid, control="runtime", owner_actor_id=owner
            )

    async def stop(owner, run):
        stops.append(run)
        if len(stops) == 1:
            raise RuntimeError("stop temporarily unavailable")
        executor.receipts[run] = {"state": "failed", "error": "stopped"}
        start = datetime.now(UTC)
        executor.meters[run] = ScriptContainerMeter(
            run_id=run,
            job_uid=uuid4(),
            pod_uid=uuid4(),
            container_id="test/container",
            started_at=start,
            finished_at=start + timedelta(seconds=2),
        )

    async def release(owner, run):
        releases.append(run)
        if len(releases) == 1:
            raise RuntimeError("Job deletion temporarily unavailable")

    executor.prepare, executor.request_stop, executor.cancel = prepare, stop, release
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        (cid,) = stops
        async with repo.transaction():
            await session.execute(
                text("""
                UPDATE workbench_budget_ledger SET created_at=now()-interval '301 seconds'
                WHERE script_call_id=:cid AND entry='reserve'
            """),
                {"cid": cid},
            )
        pending = (await snapshot(repo))["metered_scripts"]
        assert pending["pending"] == 1 and pending["oldest_seconds"] >= 300
        assert pending["alert"]
        assert (await repo.capability_call(OWNER, cid))["detail"]["result"][
            "stop_requested"
        ]
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        await svc.delivery.reconcile_scripts()  # stop the original reservation
        await svc.delivery.reconcile_scripts()  # settle its meter; first deletion fails
        pending = (await snapshot(repo))["metered_scripts"]
        assert pending["pending"] == 1 and pending["alert"]
        assert "consume" in await repo.script_budget_entries(cid)
        for _ in range(3):
            await svc.delivery.reconcile_scripts()
        assert (await snapshot(repo))["metered_scripts"] == {
            "pending": 0,
            "oldest_seconds": 0,
            "alert": False,
        }
        assert executor.calls == [] and stops == [cid, cid] and releases == [cid, cid]
        assert (await repo.capability_call(OWNER, cid))["status"] == "failed"
        assert (await repo.get_task(tid))["budget"]["used"] == "0.020000"


def test_direct_service_evidence_requires_null_asset_and_connection():
    from types import SimpleNamespace

    from app.domain.workbench.formal_adapter import call_matches_source

    source = SimpleNamespace(kind="service_function", asset_id=None)
    assert call_matches_source({"source_asset_id": None, "connection_id": None}, source)
    for field in ("source_asset_id", "connection_id"):
        assert not call_matches_source({field: "None"}, source)


async def test_withdraw_version_preserves_other_revisions_and_stops_old_tasks(db):
    sid, req, service, _ = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        await preview(svc, OWNER, req)
        tid = await confirm(svc, sid, req)
        edit = SourceDraft(
            kind="script",
            name="revised",
            content="second",
            program_contract=program_contract(entry="revised.py"),
        )
        async with repo.transaction():
            second = await repo.register_direct_revision(OWNER, req.source_id, 2, edit)
        with pytest.raises(NotFound):
            async with repo.transaction():
                await withdraw(repo, str(uuid4()), req.source_id, 2, second["digest"])
        await withdraw(repo, OWNER, req.source_id, 1, req.digest)
        async with repo.transaction():
            [active] = await repo.direct_registrations(OWNER)
            assert active["version"] == 2
            assert await repo.get_task(tid, owner_actor_id=OWNER)
            assert (
                await repo.direct_revision(OWNER, req.source_id, 2, second["digest"])
            )["content"] == "second"
            assert (
                await repo.direct_revision(
                    OWNER, req.source_id, 1, req.digest, management=True
                )
            )["content"] == "print(1)"
            assert (await repo.register_direct_revision(OWNER, req.source_id, 3, edit))[
                "version"
            ] == 3
        with pytest.raises(NotFound):
            async with repo.transaction():
                await repo.direct_revision(OWNER, req.source_id, 1, req.digest)
        with pytest.raises(NotFound):
            await preview(svc, OWNER, req)
        await drive_script(svc, tid)
        task = await repo.get_task(tid)
        assert task["state"] in ("REJECTED", "FAILED")
        assert not task["active_attempt_id"]


@pytest.mark.parametrize(
    "change",
    [
        "digest",
        "registration",
        "step",
        "replaced",
        "meter",
        "duplicate",
        "image",
        "version_type",
    ],
)
async def test_script_history_requires_original_binding_and_metering(db, change):
    from sqlalchemy import text

    sid, req, service, executor = await setup(db, "script")
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        await svc.delivery.reconcile_scripts()
        await drive_script(svc, tid)
        [cid] = executor.calls
        assert (await script_evidence(repo, tid)).ledger_amount == "0.040000"
        async with repo.transaction():
            if change == "duplicate":
                call = await repo.capability_call(OWNER, cid)
                await repo.add_call(
                    {
                        **call,
                        "id": str(uuid4()),
                        "call_key": "ambiguous-record",
                        "digest": "a" * 64,
                    }
                )
            else:
                statement = {
                    "digest": "update workbench_calls set digest='bad' where id=:id",
                    "image": "update workbench_calls set detail=jsonb_set(detail,'{program_image}','{}') where id=:id",
                    "version_type": "update workbench_calls set detail=jsonb_set(detail,'{source,version}','true') where id=:id",
                    "registration": "update workbench_calls set registration_digest='bad' where id=:id",
                    "step": "update workbench_attempts set step_version='2' where task_id=:tid",
                    "replaced": "update workbench_attempts set refs=jsonb_set(refs,'{capability_call_id}',to_jsonb(cast(:other as text))) where task_id=:tid",
                    "meter": "update workbench_budget_ledger set script_evidence='{}' where script_call_id=:id and entry='consume'",
                }[change]
                result = await s.execute(
                    text(statement), {"id": cid, "tid": tid, "other": str(uuid4())}
                )
                assert result.rowcount == 1
        record = await script_evidence(repo, tid)
        assert record.operation_status == ("succeeded" if change == "meter" else None)
        assert record.ledger_amount is None and record.ledger_currency is None
        assert executor.calls == [cid]


async def test_pre_retirement_script_cannot_be_dispatched_from_an_old_expert_session(
    db,
):
    from instruction_history_fixture import accepted_source

    from app.application.workbench.source_tasks import resolve, script_quote
    from app.domain.workbench.source_tasks import SourceTask

    sid, req, service, executor = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        snap = SourceTask(
            owner=UUID(OWNER),
            session_id=sid,
            source=await resolve(repo, OWNER, req),
            arguments=req.arguments,
            budget_limit=Decimal(1),
            quote=dict(script_quote(svc)),
        )
        tid = await accepted_source(repo, snap, "pre-retirement-program")
        await drive_script(svc, tid)
        assert (await repo.get_task(tid))["state"] == "REJECTED"
        assert not await repo.list_task_calls(
            OWNER, tid
        ) and not await repo.list_attempts(tid)
        assert not executor.calls
