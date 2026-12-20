import base64
import json
from functools import partial
from uuid import UUID, uuid4

import pytest
from model_connection_fixture import register_model
from test_formal_script_execution_db import TARIFF, Executor
from test_instruction_requests_db import PRICES, ROUTE
from test_program_contracts import program_contract
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.execution_evidence import execution_evidence
from app.application.workbench.instruction_requests import InstructionRequests
from app.application.workbench.ledger import Ledger
from app.application.workbench.source_tasks import drive_script, preview, submit
from app.bootstrap.workbench import capability_service
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.registry_sources import SourceDraft
from app.domain.workbench.source_tasks import SourceTaskConfirmation, SourceTaskInput
from app.infrastructure.workbench.repository import WorkbenchRepository


async def setup(db, kind, script="print(1)", *, contract=None, arguments=None):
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
                    program_contract=contract or program_contract(
                        {"to": {"type": "string"}},
                        {"receipt": {"type": "string"}},
                        entry="run.py",
                    ),
                )
                source = await repo.register_direct_revision(OWNER, uuid4(), 1, draft)
    request = SourceTaskInput(
        source_id=source["source_id"],
        version=1,
        digest=source["digest"],
        arguments=arguments if arguments is not None else {"to": "office"},
        budget_limit="1",
    )
    executor = Executor()
    executor.url = TARIFF.provisioner_url

    def service(repo):
        svc = capability_service(repo)
        svc.script_executor = executor
        svc.operations.script_tariff = TARIFF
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


async def confirm(svc, sid, req):
    from app.application.workbench.source_tasks import hand_over_source, resolve
    from app.domain.workbench.source_tasks import SourceTask

    source, _ = await resolve(svc.repo, OWNER, req)
    if source.kind == "instruction":
        with pytest.raises(CapabilityError, match="Only an active program"):
            await preview(svc, OWNER, sid, req)
        # A previously accepted task remains identifiable by its original receipt.
        session = await svc.repo.get_session(str(sid), owner_actor_id=OWNER)
        model = await svc.instruction_service(svc.formal_sources, OWNER)
        snap = SourceTask(
            owner=UUID(str(OWNER)),
            session_id=sid,
            source=source,
            arguments=req.arguments,
            budget_limit=req.budget_limit,
            quote=await model.account_quote(OWNER, session, "CNY"),
        )
        async with svc.repo.transaction():
            await hand_over_source(svc.repo, OWNER, snap, "source-task-01")
    else:
        snap = await preview(svc, OWNER, sid, req)
    body = SourceTaskConfirmation(
        **req.model_dump(),
        approval_digest=snap.task_columns()["pack_digest"],
        idempotency_key="source-task-01",
    )
    first = await submit(svc, OWNER, sid, body)
    assert (await submit(svc, OWNER, sid, body))["task_id"] == first["task_id"]
    with pytest.raises(IdempotencyConflict):
        await submit(
            svc, OWNER, sid, body.model_copy(update={"arguments": {"to": "another"}})
        )
    return first["task_id"]


async def script_evidence(repo, tid):
    [source] = await repo.list_task_events(tid, types=("attempt/opened",))
    entry = await execution_evidence(
        repo, str(source["session_id"]), str(source["id"]), OWNER
    )
    assert (
        entry.path == "program" and entry.reported_model is None and entry.calls is None
    )
    return entry


async def test_script_uses_confirmed_version_and_recovers_receipt(db):
    sid, req, service, executor = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        with pytest.raises(NotFound):
            await preview(svc, str(uuid4()), sid, req)
        from app.domain.workbench.source_tasks import SourceTask, digest

        active = (await preview(svc, OWNER, sid, req)).task_columns()
        invalid_inputs = req.model_copy(update={"arguments": {"to": 12}})
        with pytest.raises(CapabilityError, match="input contract"):
            await preview(svc, OWNER, sid, invalid_inputs)
        archived = {**active["pack_snapshot"], "review_rounds": 2}
        with pytest.raises(CapabilityError, match="Invalid registered source task"):
            SourceTask.load(
                {
                    **active,
                    "pack_snapshot": archived,
                    "pack_digest": digest(archived),
                    "owner_actor_id": OWNER,
                    "session_id": sid,
                }
            )
        tid = await confirm(svc, sid, req)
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
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        await drive_script(svc, tid)
        await svc.reconcile_scripts()
        await drive_script(svc, tid)
        task = await repo.get_task(tid)
        assert task["state"] == "SUCCEEDED", task.get("reason")
        assert len(executor.calls) == len(frames) == 1
        assert len(frames[0]["files"]) == 1
        assert base64.b64decode(frames[0]["files"][0]["data_base64"]) == b"print(1)"
        assert task["budget"]["used"] == "0.040000"
        artifact = await repo.get_artifact(
            task_id=tid, name="registry-result", version=1
        )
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
    assert base64.b64decode(frames[0]["files"][0]["data_base64"]).decode() == DATE_DIFFERENCE_PROGRAM
    assert json.loads(base64.b64decode(frames[0]["inputs"][0]["data_base64"])) == {
        "start_date": "2026-12-01",
        "end_date": "2026-12-20",
    }


@pytest.mark.parametrize("withdraw_source", [False, True])
async def test_instruction_uses_registered_text_and_revocation_blocks_claim(
    db, withdraw_source
):
    sid, req, service, _ = await setup(db, "instruction")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        ledger = Ledger(repo)
        await ledger.transition(tid, "VALIDATING")
        await ledger.transition(tid, "QUEUED")
        model = await svc.instruction_service(svc.formal_sources, OWNER)
        aid = await model.open(OWNER, tid, caller="registry-source", managed=True)
        task = await repo.get_task(tid)
        quote, job = await model.authority(OWNER, task, "registry-source")
        assert job["input"] == {
            "instructions": "把本次参数概括为一句话。",
            "arguments": {"to": "office"},
        }
        if withdraw_source:
            from sqlalchemy import text

            async with repo.transaction():
                await repo.session.execute(
                    text(
                        "UPDATE workbench_registry_sources SET withdrawn_at=now() WHERE owner_actor_id=:owner AND source_id=:source"
                    ),
                    {"owner": OWNER, "source": req.source_id},
                )
        else:
            await ledger.request_cancel(tid, control="runtime", owner_actor_id=OWNER)
        with pytest.raises(NotFound if withdraw_source else CapabilityError):
            await model.claim(
                OWNER,
                tid,
                aid,
                caller="registry-source",
                credential_id=quote["credential_id"],
                turn_id="a",
                body={},
            )


async def test_registered_instruction_through_dedicated_runner(db):
    from contextlib import asynccontextmanager

    from test_instruction_runner_db import drive, stack

    from app.domain.workbench.instruction_requests import leaf_responses_body
    from app.domain.workbench.source_tasks import instruction_input

    async def source_case(db):
        sid, req, service, _ = await setup(db, "instruction")

        @asynccontextmanager
        async def host():
            async with db() as session:
                svc = service(WorkbenchRepository(session))
                yield await svc.instruction_service(svc.formal_sources, OWNER)

        async with db() as session:
            repo = WorkbenchRepository(session)
            tid = await confirm(service(repo), sid, req)
            async with repo.transaction():
                from instruction_history_fixture import instruction_row

                await instruction_row(repo, OWNER, req.source_id, 2, "摘要", "新版")
            [cred] = await repo.list_credentials(OWNER)
        wire = leaf_responses_body(
            instruction_input("把本次参数概括为一句话。", req.arguments),
            ROUTE.model,
            ROUTE.output_tokens,
        )
        wire["input"] = wire["input"][-1:]
        return host, tid, {"id": str(cred["id"])}, wire

    s = await stack(db, setup_case=source_case, result={"result": "ready"})
    s.units.ready = True
    await drive(s)
    async with s.host() as model:
        done = await model.repo.get_task(s.task)
        assert done["state"] == "SUCCEEDED"
        from app.application.workbench.resource_history import detail

        evidence = await detail(model.repo, OWNER, s.task)
        assert evidence.status == "succeeded" and evidence.resource == "skill"
    # A redelivered command for the final task must not schedule another driver.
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
    async with s.host() as model:
        task = await model.repo.get_task(s.task)
        assert task["state"] == "SUCCEEDED", task.get("reason")
        assert len(s.turns) == 1 and len(s.provider_requests) == 1
        artifact = await model.repo.get_artifact(
            task_id=s.task, name="formal-step:direct", version=1
        )
        assert artifact["content"] == {"result": "ready"}


async def test_web_approval_and_changed_authority_between_prepare_and_input(db):
    from httpx import ASGITransport, AsyncClient
    from test_formal_method_use_routes_db import application

    from app.domain.workbench.states import TaskState

    sid, req, service, executor = await setup(db, "script")
    app = application(db, service)
    path = f"/api/workbench/sessions/{sid}/method-skill-center/source-tasks"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as web:
        form = req.model_dump(mode="json")
        quote = await web.post(path + "/preview", json=form)
        assert quote.status_code == 200, quote.text
        body = {
            **form,
            "approval_digest": quote.json()["approval_digest"],
            "idempotency_key": "registered-web-01",
        }
        mismatch = await web.post(path, json={**body, "arguments": {"to": "different"}})
        assert mismatch.status_code >= 400
        made = await web.post(path, json=body)
        assert made.status_code == 200, made.text
        tid = made.json()["task_id"]

        async def cancel_before_input(owner, run, payload):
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
            calls = await service(repo).calls(OWNER, sid)
            from app.domain.workbench.capability_contract import Call

            assert (
                Call.model_validate(calls[0]).detail.execution_kind == "registry_script"
            )
        events = await web.post(
            "/api/workbench/method-skill-center/usage/search", json={"task_id": tid}
        )
        assert events.status_code == 200, events.text
        assert events.json()["total"] >= 1
        [event] = events.json()["items"]
        assert event["record_id"] == str(calls[0]["id"])
        evidence = (
            await web.get(
                "/api/workbench/method-skill-center/usage/" + event["record_id"]
            )
        ).json()
        assert evidence["evidence"] == req.digest and evidence["control"] == "CANCELLED"
        again = await web.post(path, json=body)
        assert again.json()["task_id"] == tid and not again.json()["created"]


@pytest.mark.skipif(
    __import__("os").environ.get("RUN_REGISTRY_SCRIPT_CONTAINER") != "1",
    reason="uses the local isolated script image",
)
async def test_registered_source_executes_in_real_worker(db):
    from script_worker_support import run_script_image
    from test_formal_script_execution_db import SOURCE

    sid, req, service, executor = await setup(db, "script", SOURCE)
    # The worker returns the actual artifact. Only provisioning and the four
    # seconds of test metering come from the adapter.
    adapter_start = executor.start
    starts = []

    async def run_image(owner, run, body):
        assert not starts
        starts.append(run)
        result = await run_script_image(body)
        assert result["exit_code"] == 0 and result["artifact_error"] is None
        [artifact] = result["artifacts"]
        assert artifact["path"] == "result.json"
        assert json.loads(base64.b64decode(artifact["data_base64"])) == {
            "receipt": "office"
        }
        await adapter_start(owner, run, body)
        executor.receipts[run]["result"] = result

    executor.start = run_image
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        await svc.reconcile_scripts()
        await drive_script(svc, tid)
        assert (await repo.get_task(tid))["state"] == "SUCCEEDED"
        artifact = await repo.get_artifact(
            task_id=tid, name="registry-result", version=1
        )
        assert artifact["content"] == {"receipt": "office"}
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
        assert starts == executor.calls and len(starts) == 1
        assert (
            sum(row["entry"] == "consume" for row in await repo.ledger_list(tid)) == 1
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
    receipt = executor.receipts.pop(cid)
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
        await svc.reconcile_scripts()
        await drive_script(svc, tid)
        assert (await repo.get_task(tid))["state"] == "FAILED"
        assert (await repo.capability_call(OWNER, cid))["status"] == "unknown"
        pending = await script_evidence(repo, tid)
        assert pending.operation_status == "unknown" and pending.ledger_amount is None
        async with repo.transaction():
            await repo.withdraw_direct_source(
                OWNER, req.source_id, req.version, req.digest
            )
        executor.receipts[cid] = receipt
        await svc.reconcile_scripts()
        await svc.reconcile_scripts()
        await drive_script(svc, tid)
        assert (await repo.get_task(tid))["budget"]["used"] == "0.040000"
        assert (await repo.get_task(tid))["state"] == "FAILED"
        observed = (await repo.capability_call(OWNER, cid))["status"]
        late = await script_evidence(repo, tid)
        assert late.operation_status == observed and late.ledger_amount == "0.040000"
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

    executor.prepare, executor.stop_metered, executor.cancel = prepare, stop, release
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
        await svc.reconcile_scripts()  # stop the original reservation
        await svc.reconcile_scripts()  # settle its meter; first deletion fails
        pending = (await snapshot(repo))["metered_scripts"]
        assert pending["pending"] == 1 and pending["alert"]
        assert "consume" in await repo.script_budget_entries(cid)
        for _ in range(3):
            await svc.reconcile_scripts()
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


async def test_withdraw_source_blocks_all_revisions_and_stale_confirmations(db):
    sid, req, service, _ = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = service(repo)
        await preview(svc, OWNER, sid, req)
        tid = await confirm(svc, sid, req)
        edit = SourceDraft(
            kind="script",
            name="revised",
            content="second",
            program_contract=program_contract(entry="revised"),
        )
        async with repo.transaction():
            second = await repo.register_direct_revision(OWNER, req.source_id, 2, edit)
        with pytest.raises(NotFound):
            async with repo.transaction():
                await repo.withdraw_direct_source(
                    str(uuid4()), req.source_id, 2, second["digest"]
                )
        with pytest.raises(StaleStateVersion):
            async with repo.transaction():
                await repo.withdraw_direct_source(OWNER, req.source_id, 1, req.digest)
        for _ in range(2):
            async with repo.transaction():
                await repo.withdraw_direct_source(
                    OWNER, req.source_id, 2, second["digest"]
                )
        async with repo.transaction():
            assert not await repo.direct_registrations(OWNER)
            assert await repo.get_task(tid, owner_actor_id=OWNER)
        for version, digest in [(1, req.digest), (2, second["digest"])]:
            with pytest.raises(NotFound):
                async with repo.transaction():
                    await repo.direct_revision(OWNER, req.source_id, version, digest)
        with pytest.raises(StaleStateVersion):
            async with repo.transaction():
                await repo.register_direct_revision(OWNER, req.source_id, 3, edit)
        with pytest.raises(NotFound):
            await preview(svc, OWNER, sid, req)
        await drive_script(svc, tid)
        task = await repo.get_task(tid)
        assert task["state"] in ("REJECTED", "FAILED")
        assert not task["active_attempt_id"]


@pytest.mark.parametrize(
    "change", ["digest", "registration", "step", "replaced", "meter", "duplicate"]
)
async def test_script_history_requires_original_binding_and_metering(db, change):
    from sqlalchemy import text

    sid, req, service, executor = await setup(db, "script")
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        tid = await confirm(svc, sid, req)
        await drive_script(svc, tid)
        await svc.reconcile_scripts()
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
