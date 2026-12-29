"""Real ledger: scoped package execution, one approval, revocation and durable outputs."""

import asyncio
import base64
import hashlib
import io
import json
import zipfile

import pytest
from skill_import_fixture import Example, decide_example, install_example
from sqlalchemy import text
from test_capabilities_db import service
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from tool_invocation_support import ObservedCapabilityTransport, request_call

from app.domain.workbench.capabilities import (
    ActionDecision,
    CapabilityError,
    tool_key,
)
from app.domain.workbench.execution_receipts import Delivery, ExecutionTarget
from app.domain.workbench.script_contract_generated import SCRIPT_REVISION
from app.domain.workbench.skill_installation import ArchiveInput
from app.infrastructure.workbench.repository import WorkbenchRepository


class Executor:
    target = ExecutionTarget(endpoint="http://localhost", revision=SCRIPT_REVISION)

    def __init__(self):
        self.started, self.cancelled, self.signals = [], [], []
        self.receipt = {"state": "running"}

    async def prepare(self, owner, run, body):
        return None

    async def start(self, owner, run, body):
        self.started.append((owner, run, body))

    async def status(self, owner, run):
        return Delivery(run_id=run, executor_digest=self.target.key, **self.receipt)

    async def request_stop(self, owner, run):
        self.signals.append((owner, run))

    async def cancel(self, owner, run):
        self.cancelled.append((owner, run))


async def setup(db):
    _, _, sid = await seed(db, kind="expert")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("SKILL.md", "Run scripts/calculate.py")
        z.writestr("scripts/calculate.py", "print(42)")
        z.writestr("references/source.txt", "21")
    executor = Executor()
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.script_executor = executor
        asset = await install_example(
            svc,
            OWNER,
            Example(
                source=ArchiveInput(
                    kind="zip",
                    archive_base64=base64.b64encode(archive.getvalue()).decode(),
                ),
                name="calculate",
                description="Calculate",
                version="1",
            ),
        )
        from selection_fixture import prepare_package_script
        from test_skill_package_db import select_skill

        from app.domain.workbench.projects import ExecutionScene

        await select_skill(svc, sid, asset)
        guide = await svc.turns.prepare(OWNER, sid, scene=ExecutionScene.CONVERSATION)
        assert (
            tool_key(asset["id"], "skill_run")
            not in guide["config"]["mcp_servers.sunmoon_capabilities"]["enabled_tools"]
        )
        prepared = await prepare_package_script(svc, OWNER, sid, asset)
        cfg = prepared["config"]["mcp_servers.sunmoon_capabilities"]
        token = cfg["http_headers"]["Authorization"].removeprefix("Bearer ")
        key = tool_key(asset["id"], "skill_run")
        assert key in cfg["enabled_tools"]
    return sid, executor, asset, key, token


async def approve(svc, sid, key, token):
    staged = await request_call(
        svc, sid, token, key, {"path": "scripts/calculate.py", "stdin": "21"}
    )
    call = await svc.repo.capability_call(OWNER, staged["call_id"])
    decision = ActionDecision(
        decision="accept",
        token=call["detail"]["approval_token"],
        subject_digest=call["digest"],
    )
    return await svc.actions.decide(OWNER, call["id"], decision), decision


def finished_receipt():
    return {
        "state": "finished",
        "result": {
            "exit_code": 0,
            "stdout": "42",
            "stderr": "",
            "timed_out": False,
            "received_inputs": [],
            "capture": {"stdout": "complete", "stderr": "complete"},
            "artifacts": [
                {
                    "path": "answer.txt",
                    "data_base64": "NDI=",
                    "sha256": hashlib.sha256(b"42").hexdigest(),
                }
            ],
        },
    }


async def test_script_approval_receipt_and_artifact_redaction(db):
    sid, executor, asset, key, token = await setup(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.script_executor = executor
        with pytest.raises(CapabilityError):
            await request_call(svc, sid, token, key, {"path": "scripts/invented.py"})
        call, decision = await approve(svc, sid, key, token)
        assert call["status"] == "dispatching" and len(executor.started) == 1
        await svc.actions.decide(OWNER, call["id"], decision)
        assert len(executor.started) == 1
        supplied = executor.started[0][2]
        assert supplied["stdin"] == "21" and len(supplied["files"]) == 3
        executor.receipt = finished_receipt()
        # Opening the call ledger may precede the first runner tick after downtime.
        async with svc.repo.transaction():
            await s.execute(
                text(
                    "UPDATE workbench_calls SET updated_at=now()-interval '3 minutes' WHERE id=:id"
                ),
                {"id": call["id"]},
            )
        assert (await svc.actions.calls(OWNER, sid))[0]["status"] == "dispatching"
        await svc.delivery.reconcile_scripts()
        assert len(executor.started) == 1
        stored = await svc.repo.capability_call(OWNER, call["id"])
        assert stored["status"] == "succeeded"
        assert stored["detail"]["result"]["artifacts"][0]["data_base64"] == "NDI="
        public = await svc.actions.calls(OWNER, sid)
        assert public[0]["source_asset_id"] == asset["id"]
        assert public[0]["connection_id"] is None
        assert public[0]["detail"]["connection_id"] is None
        assert "data_base64" not in json.dumps(public, default=str)
        assert public[0]["detail"]["result"]["artifacts"][0]["download_url"].endswith(
            "/artifacts/0"
        )
        assert executor.cancelled == [(OWNER, call["id"])]


async def test_changed_skill_executor_cannot_collect_or_cancel_started_call(db):
    from unittest.mock import AsyncMock

    from app.application.workbench.script_stops import signal_stop

    sid, executor, asset, key, token = await setup(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)
        assert len(executor.started) == 1
        assert "script_executor_digest" not in json.dumps(
            await svc.actions.calls(OWNER, sid), default=str
        )
        other = AsyncMock(
            target=ExecutionTarget(
                endpoint=executor.target.endpoint, revision="different"
            )
        )
        svc.script_executor = other
        await svc.delivery.reconcile_scripts()
        original = await svc.repo.capability_call(OWNER, call["id"])
        assert original["status"] == "dispatching" and original["receipt_problem"]
        await signal_stop(svc, OWNER, original)
        assert not other.mock_calls


@pytest.mark.parametrize("reenable", [False, True])
async def test_disabled_skill_stops_running_script(db, reenable):
    sid, executor, asset, key, token = await setup(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)
        await decide_example(svc, OWNER, asset["id"], "disable")
        if reenable:
            await decide_example(svc, OWNER, asset["id"], "enable")
        await svc.delivery.reconcile_scripts()
        pending = await svc.repo.capability_call(OWNER, call["id"])
        assert pending["status"] == "dispatching"
        assert pending["detail"]["result"]["stop_requested"]
        assert executor.signals == [(OWNER, call["id"])] and not executor.cancelled
        executor.receipt = {"state": "failed", "error": "Terminated"}
        await svc.delivery.reconcile_scripts()
        assert (await svc.repo.capability_call(OWNER, call["id"]))["status"] == "failed"
        assert (
            executor.cancelled == [(OWNER, call["id"])] and len(executor.started) == 1
        )


async def test_http_script_waits_for_real_result_and_protects_download(db):
    from httpx import AsyncClient
    from test_capability_routes_db import application
    from test_workbench_ledger_db import OTHER
    from test_workbench_routes import principal

    from app.interfaces.endpoints import capability_routes as routes
    from app.interfaces.http.middleware.auth import get_web_current_user

    sid, executor, asset, key, token = await setup(db)
    app = application(db, None)

    async def configured():
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            svc.script_executor = executor
            yield svc

    app.dependency_overrides[routes.service] = configured
    app.dependency_overrides[routes.method_read_service] = configured
    async with AsyncClient(
        transport=ObservedCapabilityTransport(app, db), base_url="http://testserver"
    ) as http:
        pending = asyncio.create_task(
            http.post(
                f"/api/mcp/capabilities/{sid}",
                headers={"Authorization": "Bearer " + token},
                json={
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": key,
                        "arguments": {"path": "scripts/calculate.py"},
                    },
                },
            )
        )
        try:
            for _ in range(100):
                async with db() as s:
                    calls = await WorkbenchRepository(s).capability_calls(OWNER, sid)
                if calls:
                    break
                await asyncio.sleep(0.02)
            assert calls and not pending.done()
            call = calls[0]
            response = await http.post(
                f"/api/workbench/capability-calls/{call['id']}/decision",
                json={
                    "decision": "accept",
                    "token": call["detail"]["approval_token"],
                    "subject_digest": call["digest"],
                },
            )
            assert (
                response.status_code == 200
                and response.json()["status"] == "dispatching"
            )
            assert not pending.done()
            executor.receipt = {
                "state": "finished",
                "result": {
                    "exit_code": 0,
                    "stdout": "42",
                    "stderr": "",
                    "timed_out": False,
                    "received_inputs": [],
                    "capture": {"stdout": "complete", "stderr": "complete"},
                    "artifacts": [
                        {
                            "path": "answer.txt",
                            "data_base64": "NDI=",
                            "sha256": hashlib.sha256(b"42").hexdigest(),
                        }
                    ],
                },
            }
            async with db() as s:
                svc = service(WorkbenchRepository(s))
                svc.script_executor = executor
                await svc.delivery.reconcile_scripts()
            finished = await asyncio.wait_for(pending, 5)
            assert (
                finished.status_code == 200
                and "text/event-stream" in finished.headers["content-type"]
            )
            message = json.loads(
                next(
                    line[6:]
                    for line in finished.text.splitlines()
                    if line.startswith("data: ")
                )
            )
            receipt = json.loads(message["result"]["content"][0]["text"])
            assert (
                receipt["status"] == "succeeded" and "data_base64" not in finished.text
            )
            download = f"/api/workbench/capability-calls/{call['id']}/artifacts/0"
            assert (await http.get(download)).content == b"42"
            import os
            from pathlib import Path

            if os.environ.get("CAPABILITY_UI_OUT"):
                out = Path(os.environ["CAPABILITY_UI_OUT"])
                await asyncio.to_thread(out.mkdir, parents=True, exist_ok=True)
                for name, path in [
                    ("catalog", "/api/workbench/capabilities"),
                    ("selection", f"/api/workbench/sessions/{sid}/capabilities"),
                    ("calls", f"/api/workbench/sessions/{sid}/capability-calls"),
                ]:
                    captured = await http.get(path)
                    assert captured.status_code == 200
                    (out / (name + ".json")).write_text(captured.text)
                (out / "dispatching.json").write_text(response.text)
            app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
            assert (await http.get(download)).status_code == 404
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("action", ["stop", "disable", "remove"])
async def test_completed_receipt_precedes_stop_and_cleanup(db, action):
    sid, executor, asset, key, token = await setup(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)
        executor.receipt = finished_receipt()
        if action == "stop":
            await svc.delivery.cancel_script(OWNER, call["id"])
        else:
            await decide_example(svc, OWNER, asset["id"], action)
        assert not executor.cancelled
        await svc.delivery.reconcile_scripts()
        saved = await svc.repo.capability_call(OWNER, call["id"])
        assert saved["status"] == "succeeded"
        assert saved["detail"]["result"]["stdout"] == "42"
        assert saved["detail"]["result"]["artifacts"][0]["data_base64"] == "NDI="
        assert bool(saved["detail"]["result"].get("stop_requested")) == (
            action == "stop"
        )
        assert (await svc.delivery.cancel_script(OWNER, call["id"]))[
            "status"
        ] == "succeeded"
        assert len(executor.started) == 1 and executor.cancelled == [
            (OWNER, call["id"])
        ]
        assert "data_base64" not in json.dumps(
            await svc.actions.calls(OWNER, sid), default=str
        )


async def test_revocation_reaches_worker_while_status_is_unavailable(db):
    sid, executor, asset, key, token = await setup(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)
        await decide_example(svc, OWNER, asset["id"], "remove")

        async def unavailable(owner, run):
            raise TimeoutError

        executor.status = unavailable
        await svc.delivery.reconcile_scripts()
        saved = await svc.repo.capability_call(OWNER, call["id"])
        assert (
            saved["status"] == "dispatching"
            and saved["detail"]["result"]["stop_requested"]
        )
        assert executor.signals == [(OWNER, call["id"])]
        # The first signal advanced the call revision. Persist backoff against that revision.
        await svc.delivery.reconcile_scripts()
        saved = await svc.repo.capability_call(OWNER, call["id"])
        assert saved["receipt_problem"] == "collector_unavailable:TimeoutError"
        assert saved["receipt_retry_at"] is not None
        await svc.delivery.reconcile_scripts()
        assert executor.signals == [(OWNER, call["id"])] * 2
        assert len(executor.started) == 1 and not executor.cancelled


def test_merge_stop_preserves_all_other_claim_fields():
    from app.application.workbench.script_stops import merge_skill_stop
    from app.domain.workbench.capabilities import digest

    original = {"execution_kind": "skill_script", "revision": 2}
    pending = {"message": "Stop requested", "stop_requested": True}
    receipt = {**original, "result": {"exit_code": 0}}
    for change in ({"revision": 3}, {"result": {**pending, "extra": True}}):
        claim, _ = merge_skill_stop(
            {**original, "result": pending, **change}, digest(original), receipt
        )
        assert digest(claim) != digest(original)


async def test_user_can_stop_script_without_relaunch(db):
    sid, executor, _, key, token = await setup(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)

        async def delayed(owner, run):
            executor.signals.append((owner, run))
            raise TimeoutError

        executor.request_stop = delayed
        for _ in range(2):
            stopped = await svc.delivery.cancel_script(OWNER, call["id"])
            assert stopped["status"] == "dispatching"
            assert stopped["detail"]["result"]["stop_requested"] is True
        assert executor.signals == [(OWNER, call["id"])]
        assert not executor.cancelled
        executor.receipt = {"state": "failed", "error": "Execution terminated"}
        await svc.delivery.reconcile_scripts()
        saved = await svc.repo.capability_call(OWNER, call["id"])
        assert saved["status"] == "failed"
        assert saved["detail"]["result"] == dict(
            stop_requested=True, isError=True, message="Execution terminated"
        )
        assert (
            executor.cancelled == [(OWNER, call["id"])] and len(executor.started) == 1
        )


async def test_stop_during_status_lookup_preserves_completion_and_does_not_submit_twice(
    db,
):
    sid, executor, _, key, token = await setup(db)
    async with db() as s:
        svc = service(WorkbenchRepository(s))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)

        async def race(owner, run):
            async with db() as other:
                second = service(WorkbenchRepository(other))
                second.script_executor = executor
                await second.delivery.cancel_script(owner, run)
            return Delivery(
                run_id=run, executor_digest=executor.target.key, **finished_receipt()
            )

        executor.status = race
        await svc.delivery.reconcile_scripts()
        await svc.delivery.reconcile_scripts()
        stored = await svc.repo.capability_call(OWNER, call["id"])
        assert (
            stored["status"] == "succeeded"
            and stored["detail"]["result"]["stop_requested"]
        )
        assert (
            len(executor.started)
            == len(executor.signals)
            == len(executor.cancelled)
            == 1
        )
        events = await svc.repo.list_events(session_id=sid, after_cursor=0, limit=500)
        assert sum(row["type"] == "capability/action_completed" for row in events) == 1


@pytest.mark.parametrize("fault", [TimeoutError, RuntimeError])
async def test_input_ack_lost_check_only_the_original_job(db, fault):
    sid, executor, _, key, token = await setup(db)

    async def lost(owner, run, body):
        executor.started.append((owner, run, body))
        raise fault("private failure after delivery")

    executor.start = lost
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)
        assert call["status"] == "dispatching"
        saved = await svc.repo.capability_call(OWNER, call["id"])
        assert saved["receipt_problem"] == f"input_unconfirmed:{fault.__name__}"
        executor.receipt = finished_receipt()
        await svc.delivery.reconcile_scripts()
        assert (await svc.repo.capability_call(OWNER, call["id"]))[
            "status"
        ] == "succeeded"
        assert len(executor.started) == 1 and executor.started[0][1] == call["id"]


async def test_input_connect_failure_closes_prepared_job_without_a_second_delivery(db):
    from app.domain.workbench.capabilities import ScriptInputNotSent

    sid, executor, _, key, token = await setup(db)
    attempts = []

    async def fail(owner, run, body):
        attempts.append(run)
        raise ScriptInputNotSent("Input connection never opened")

    executor.start = fail
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)
        await svc.delivery.reconcile_scripts()
        assert attempts == [call["id"]]
        assert executor.cancelled == [(OWNER, call["id"])]
        assert call["status"] == "failed"


@pytest.mark.parametrize("kind", ["formal_script", "registry_script"])
async def test_successful_script_download_uses_owners_call_and_requires_completion(
    kind,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from test_workbench_routes import principal

    from app.interfaces.endpoints.capability_routes import script_artifact

    call_id = uuid4()
    recorded = {
        "status": "succeeded",
        "detail": {
            "execution_kind": kind,
            "result": {"artifacts": [{"path": "report.txt", "data_base64": "NDI="}]},
        },
    }
    repo = SimpleNamespace(capability_call=AsyncMock(return_value=recorded))
    response = await script_artifact(
        call_id, 0, principal(OWNER), SimpleNamespace(repo=repo)
    )
    assert response.body == b"42"
    assert response.headers["content-disposition"].endswith("report.txt")
    repo.capability_call.assert_awaited_once_with(OWNER, str(call_id))
    recorded["status"] = "failed"
    refused = await script_artifact(
        call_id, 0, principal(OWNER), SimpleNamespace(repo=repo)
    )
    assert refused.status_code == 404


async def test_twenty_unavailable_script_receipts_do_not_starve_the_next_one(
    db, monkeypatch
):
    from uuid import uuid4

    sid, executor, _, key, token = await setup(db)
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        svc.script_executor = executor
        call, _ = await approve(svc, sid, key, token)
        # Clone the accepted dispatch for separate operations in this disposable database.
        async with svc.repo.transaction():
            for n in range(20):
                await session.execute(
                    text("""INSERT INTO workbench_calls SELECT
                    (jsonb_populate_record(NULL::workbench_calls,to_jsonb(c) || jsonb_build_object(
                    'id',CAST(:new_id AS text),'call_key',CAST(:key AS text),'digest',md5(CAST(:key AS text)) || md5(CAST(:new_id AS text)),
                    'updated_at',c.updated_at-interval '1 minute'))).* FROM workbench_calls c WHERE c.id=:id"""),
                    {"new_id": str(uuid4()), "key": f"older-{n}", "id": call["id"]},
                )

        async def status(owner, run):
            if str(run) != str(call["id"]):
                raise RuntimeError("provider unavailable")
            return Delivery(
                run_id=run,
                executor_digest=executor.target.key,
                **{
                    "state": "finished",
                    "result": {
                        "exit_code": 0,
                        "stdout": "42",
                        "stderr": "",
                        "timed_out": False,
                        "received_inputs": [],
                        "capture": {"stdout": "complete", "stderr": "complete"},
                        "artifacts": [],
                    },
                },
            )

        monkeypatch.setattr(executor, "status", status)
        await svc.delivery.reconcile_scripts()
        assert (await svc.repo.capability_call(OWNER, call["id"]))[
            "status"
        ] == "dispatching"
        await svc.delivery.reconcile_scripts()
        assert (await svc.repo.capability_call(OWNER, call["id"]))[
            "status"
        ] == "succeeded"
        pending = await session.scalar(
            text(
                "SELECT count(*) FROM workbench_calls WHERE receipt_retry_at IS NOT NULL AND receipt_problem LIKE 'collector_unavailable:%'"
            )
        )
        assert pending == 20


async def test_package_script_requires_this_turn_complete_own_guide_even_without_id(db):
    from tool_invocation_support import read_skill

    from app.application.workbench.skill_use import FIELD
    from app.domain.workbench.errors import Forbidden
    from app.domain.workbench.message_resources import MessageResources

    sid, executor, asset, key, _ = await setup(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        svc.script_executor = executor
        selected = await repo.capability_selection(OWNER, sid)
        package = asset["id"]
        pin = MessageResources(
            mode="only",
            revision=selected["revision"],
            refs=("skill:" + package, "script:" + package),
        )
        updated = await svc.turns.prepare(OWNER, sid, binding=pin.bind(selected))
        token = updated["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].removeprefix("Bearer ")
        args = {"path": "scripts/calculate.py", "stdin": "21"}
        with pytest.raises(Forbidden, match="complete SKILL"):
            await request_call(svc, sid, token, key, args, call_id="earlier")
        entry = {"skill_id": package, "path": "SKILL.md"}
        await read_skill(svc, sid, token, {**entry, "limit": 5})
        with pytest.raises(Forbidden, match="complete SKILL"):
            await request_call(svc, sid, token, key, args, call_id="partial")
        with pytest.raises(Forbidden):
            await request_call(
                svc, sid, token, key, {**args, FIELD: sid}, call_id="unrelated"
            )
        await read_skill(svc, sid, token, {**entry, "offset": 5})
        staged = await request_call(svc, sid, token, key, args, call_id="complete")
        original = await repo.capability_call(OWNER, staged["call_id"])
        assert original["detail"]["skill_basis"]["skill_id"] == package
        assert not executor.started
