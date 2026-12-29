"""Sample approvals survive lost replies without exposing task internals."""

import asyncio
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_formal_method_use_routes_db import application
from test_registry_source_tasks_db import setup
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.application.workbench.source_tasks import drive_script
from app.domain.workbench.errors import NotFound
from app.domain.workbench.script_io import arguments_file, input_manifest
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.skill_executor import usage_receipt
from app.interfaces.http.middleware import auth

PATH = "/api/workbench/method-skill-center/program-trials"


async def review(web, body):
    quote = await web.post(PATH + "/review", json=body)
    assert quote.status_code == 200, quote.text
    assert "no-store" in quote.headers["cache-control"]
    assert "relay_user" not in quote.text and "provisioner_url" not in quote.text
    return dict(body, basis=quote.json()["basis"])


async def test_registered_comparison_requires_two_scoped_and_verified_samples(db):
    from program_control_fixture import withdraw
    from test_program_contracts import program_contract

    from app.domain.workbench.registry_sources import ProgramContract, SourceDraft

    _, first, service, executor = await setup(db, "script")
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            row = await repo.register_direct_revision(
                OWNER,
                first.source_id,
                2,
                SourceDraft(
                    kind="script",
                    name="run.py",
                    content="print(2)",
                    program_contract=ProgramContract.model_validate(
                        {
                            **program_contract(
                                {"to": {"type": "string"}},
                                {"receipt": {"type": "string"}},
                                entry="run.py",
                            ).model_dump(),
                            "alternatives": [
                                dict(
                                    kind="function",
                                    path="run.py",
                                    name="confirm",
                                    bindings={"to": "to"},
                                    result_field=None,
                                )
                            ],
                        }
                    ),
                ),
            )
    second = dict(source_id=str(first.source_id), version=2, digest=row["digest"])
    query = dict(second, baseline_version=1, baseline_digest=first.digest)
    url = PATH + "/comparison"
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as web:

        async def compare(**changes):
            return await web.get(url, params={**query, **changes})

        async def run(version, to, expected):
            trial = dict(
                version,
                trial_id=str(uuid4()),
                arguments={"to": to},
                expected={"receipt": expected},
            )
            if trial["version"] == 2:
                trial["entry_key"] = "script_file"
            appeared = await web.post(PATH, json=await review(web, trial))
            assert appeared.status_code == 200, appeared.text
            tid = appeared.json()["task_id"]
            async with db() as s:
                svc = service(WorkbenchRepository(s))
                await drive_script(svc, tid)
                await svc.delivery.reconcile_scripts()
                await drive_script(svc, tid)
            return trial["trial_id"]

        empty = await compare()
        assert empty.status_code == 200, empty.text
        assert "no-store" in empty.headers["cache-control"]
        assert empty.json()["candidate"] is empty.json()["same_inputs"] is None
        assert (await compare(version=1)).status_code == 422
        assert (await compare(baseline_digest=second["digest"])).status_code == 404
        original = await run(first.model_dump(mode="json"), "office", "office")
        assert (await compare()).json()["baseline"]["trial_id"] == original
        match = await run(second, "office", "warehouse")
        same = await compare()
        assert same.status_code == 200, same.text
        assert not any(
            k in same.text
            for k in ("office", "warehouse", "arguments", "actual", "print(")
        )
        evidence = same.json()
        assert evidence["baseline"]["comparison"] == "matched"
        assert evidence["candidate"]["comparison"] == "different"
        assert "entry_key" not in evidence["baseline"]
        assert evidence["candidate"]["entry_key"] == "script_file"
        assert evidence["same_inputs"] and evidence["same_outputs"]
        assert evidence["same_environment"] and not evidence["same_expectations"]
        different = await run(second, "other", "other")
        changed = (await compare()).json()
        assert changed["candidate"]["has_older"]
        assert changed["same_inputs"] is False
        assert changed["same_outputs"] is changed["same_expectations"] is None
        previous = (await compare(older_candidate=different)).json()
        assert previous["candidate"]["trial_id"] == match and previous["same_outputs"]
        assert (await compare(older_candidate=original)).status_code == 404
        app.dependency_overrides[auth.get_web_current_user] = lambda: principal(OTHER)
        assert (await compare()).status_code == 404
        app.dependency_overrides[auth.get_web_current_user] = lambda: principal(OWNER)
        async with db() as s:
            repo = WorkbenchRepository(s)
            async with repo.transaction():
                await withdraw(repo, OWNER, first.source_id, 1, first.digest)
        assert (await compare()).status_code == 404
        assert len(executor.calls) == 3


async def test_concurrent_trial_recovery_and_owner_scope(db):
    sid, req, service, executor = await setup(db, "script")
    app = application(db, service)
    pin = req.model_dump(mode="json", include={"source_id", "version", "digest"})
    sample = dict(req.model_dump(mode="json"), expected={"receipt": "unseen"})
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as web:
        assert (await web.get(PATH, params=pin)).json() is None
        bad = await web.post(
            PATH + "/review", json=dict(sample, expected={"receipt": True})
        )
        assert (
            bad.status_code >= 400
            and bad.json()["code"] == "program_trial_expected_invalid"
        )
        body = await review(web, sample)
        change = dict(body, expected={"receipt": "office"})
        assert (await web.post(PATH, json=change)).status_code == 409
        assert (await web.get(PATH, params=pin)).json() is None
        first, duplicate = await asyncio.gather(
            *(web.post(PATH, json=body) for _ in range(2))
        )
        assert first.status_code == duplicate.status_code == 200, (
            first.text,
            duplicate.text,
        )
        assert first.json() == duplicate.json()
        queued = first.json()
        assert queued["received_inputs"] is None
        assert queued["state"] == "queued" and queued["comparison"] == "pending"
        assert (await web.post(PATH, json=change)).status_code == 409
        tid = queued["task_id"]
        assert queued["requested_python"] == "3.13"
        assert "environment" not in queued and queued["verified_environment"] is None
        key = dict(pin, trial_id=body["trial_id"])
        async with db() as s:
            repo = WorkbenchRepository(s)
            task = await repo.get_task(tid)
            assert task["session_id"] != sid and task["project_id"] is None
            assert task["environment_id"] is None and task["thread_id"] is None
            assert (await repo.get_session(sid))["active_task_id"] is None
            assert (
                await s.scalar(
                    text(
                        "SELECT count(*) FROM workbench_sessions WHERE origin='program-trial'"
                    )
                )
                == 1
            )
            view = WorkbenchRepository(s, browser_view=True)
            with pytest.raises(NotFound):
                await view.get_task(tid, owner_actor_id=OWNER)
            with pytest.raises(NotFound):
                await view.get_session(str(task["session_id"]), owner_actor_id=OWNER)
            await drive_script(service(repo), tid)
        active = (await web.get(PATH, params=key)).json()
        assert (
            active["state"] == "running" and active["attempt_id"] and active["event_id"]
        )
        stop = PATH + "/" + body["trial_id"] + "/stop"
        assert (
            await web.post(stop, params=pin, json={"attempt_id": None})
        ).status_code == 409
        assert (await web.get(PATH, params=dict(key, version=2))).status_code == 404
        assert (
            await web.get(PATH, params=dict(key, before=body["trial_id"]))
        ).status_code == 422
        app.dependency_overrides[auth.get_web_current_user] = lambda: principal(OTHER)
        assert (await web.get(PATH, params=pin)).json() is None
        assert (await web.get(PATH, params=key)).status_code == 404
        assert (
            await web.post(stop, params=pin, json={"attempt_id": active["attempt_id"]})
        ).status_code == 404
        app.dependency_overrides[auth.get_web_current_user] = lambda: principal(OWNER)
        later = await review(
            web,
            dict(
                sample,
                trial_id=str(uuid4()),
                arguments={"to": "changed"},
                expected=None,
            ),
        )
        newer = (await web.post(PATH, json=later)).json()
        assert newer["has_older"] and newer["comparison"] == "none"
        cancel = PATH + "/" + later["trial_id"] + "/stop"
        for _ in range(2):
            stopped = await web.post(cancel, params=pin, json={"attempt_id": None})
            assert (
                stopped.status_code == 200 and stopped.json()["state"] == "stopped"
            ), stopped.text
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            await drive_script(svc, newer["task_id"])
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
            assert len(await svc.repo.list_task_calls(OWNER, tid)) == 1
        assert (await web.get(PATH, params=pin)).json() == stopped.json()
        old = await web.get(PATH, params=dict(pin, before=later["trial_id"]))
        assert old.status_code == 200 and "no-store" in old.headers["cache-control"]
        assert (
            old.json()
            == (await web.get(PATH, params=key)).json()
            == (await web.post(PATH, json=body)).json()
        )
        assert not old.json()["has_older"] and not old.json()["can_stop"]
        assert (
            old.json()["state"] == "succeeded"
            and old.json()["comparison"] == "different"
        )
        assert (
            old.json()["actual"] == {"receipt": "office"}
            and old.json()["expected"] == sample["expected"]
        )
        observed = executor.receipts[executor.calls[0]]["result"]["environment"]
        assert old.json()["requested_python"] == "3.13"
        assert old.json()["verified_environment"] == {
            "version": "3.13.14",
            "fingerprint": observed["fingerprint"],
        }
        assert old.json()["seconds"] == "4" and old.json()["amount"] == "0.040000"
        assert old.json()["exit_code"] == 0 and not any(
            x in old.text for x in ("diagnostic", "print(1)", "data_base64")
        )
        assert (
            await web.get(PATH, params=dict(pin, before=body["trial_id"]))
        ).json() is None
        assert (
            await web.get(PATH, params=dict(pin, before=str(uuid4())))
        ).status_code == 404
        assert len(executor.calls) == 1


@pytest.mark.parametrize(
    ("expected", "comparison"), [(None, "none"), ({"receipt": "office"}, "matched")]
)
async def test_trial_reports_only_verified_outputs(db, expected, comparison):
    _, req, service, executor = await setup(db, "script")
    sample = dict(req.model_dump(mode="json"), expected=expected)
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as web:
        body = await review(web, sample)
        accepted = (await web.post(PATH, json=body)).json()
        tid = accepted["task_id"]
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            await drive_script(svc, tid)
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
        key = dict(accepted["source"], trial_id=accepted["trial_id"])
        result = (await web.get(PATH, params=key)).json()
        assert result["state"] == "succeeded" and result["comparison"] == comparison
        assert result["received_inputs"] == input_manifest(
            [arguments_file(sample["arguments"])]
        )
        assert result["actual"] == {"receipt": "office"} and len(executor.calls) == 1
        async with db() as s:
            async with s.begin():
                await s.execute(
                    text(
                        "UPDATE workbench_artifacts SET content='{}' WHERE task_id=:tid"
                    ),
                    dict(tid=tid),
                )
        unclear = (await web.get(PATH, params=key)).json()
        assert unclear["state"] == "unknown" and unclear["actual"] is None
        assert unclear["comparison"] == ("unavailable" if expected else "none")
        assert len(executor.calls) == 1


@pytest.mark.parametrize("change", ["missing", "short", "substituted", "extra"])
async def test_correct_business_output_cannot_replace_input_receipt(db, change):
    _, req, service, executor = await setup(db, "script")
    webapp = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(webapp), base_url="http://testserver"
    ) as web:
        sample = dict(req.model_dump(mode="json"), expected={"receipt": "office"})
        body = await review(web, sample)
        accepted = (await web.post(PATH, json=body)).json()
        tid = accepted["task_id"]
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            await drive_script(svc, tid)
            [run] = executor.calls
            result = executor.receipts[run]["result"]
            evidence = result["received_inputs"]
            if change == "missing":
                del result["received_inputs"]
            elif change == "short":
                evidence[0]["bytes"] -= 1
            elif change == "substituted":
                evidence[0]["sha256"] = "0" * 64
            else:
                evidence.append(dict(evidence[0], name="more.json"))
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
        key = dict(accepted["source"], trial_id=accepted["trial_id"])
        for _ in range(2):
            row = (await web.get(PATH, params=key)).json()
            assert row["state"] == "failed" and row["failure"] == "delivery"
            assert row["received_inputs"] is None and row["actual"] is None
            assert row["verified_environment"] is None
            assert row["comparison"] == "unavailable" and row["amount"] == "0.040000"
        assert executor.calls == [run]


async def test_stop_stays_pending_until_original_meter_and_cannot_publish_late_result(
    db,
):
    from unittest.mock import AsyncMock

    _, req, service, executor = await setup(db, "script")
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as web:
        sample = dict(req.model_dump(mode="json"), expected={"receipt": "office"})
        body = await review(web, sample)
        accepted = (await web.post(PATH, json=body)).json()
        tid = accepted["task_id"]
        pin = accepted["source"]
        key = dict(pin, trial_id=accepted["trial_id"])
        async with db() as s:
            await drive_script(service(WorkbenchRepository(s)), tid)
        [call] = executor.calls
        saved = executor.receipts[call]
        executor.receipts[call] = {"state": "running"}
        executor.request_stop = AsyncMock()
        active = (await web.get(PATH, params=key)).json()
        stop = PATH + "/" + body["trial_id"] + "/stop"
        for _ in range(2):
            interrupted = await web.post(
                stop, params=pin, json={"attempt_id": active["attempt_id"]}
            )
            assert interrupted.status_code == 200, interrupted.text
            assert interrupted.json()["state"] == "stopping"
            assert (
                interrupted.json()["amount"] is None
                and not interrupted.json()["can_stop"]
            )
        async with db() as s:
            await service(WorkbenchRepository(s)).delivery.reconcile_scripts()
        executor.request_stop.assert_awaited_once_with(OWNER, call)
        assert (await web.get(PATH, params=key)).json()["state"] == "stopping"
        executor.receipts[call] = saved
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
        old = (await web.get(PATH, params=key)).json()
        assert old["state"] == "stopped" and old["actual"] is None
        assert old["amount"] == "0.040000" and old["comparison"] == "unavailable"
        assert executor.calls == [call]


async def test_lost_sandbox_is_rejected_before_confirmation_and_never_delivered(db):
    _, req, service, executor = await setup(db, "script")
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as web:
        body = await review(web, req.model_dump(mode="json"))
        async with db() as s, s.begin():
            await s.execute(
                text(
                    "UPDATE workbench_sandboxes SET status='deleted' WHERE owner_actor_id=:owner"
                ),
                dict(owner=OWNER),
            )
        refused = await web.post(PATH, json=body)
        assert (
            refused.status_code == 409
            and refused.json()["code"] == "stale_state_version"
        )
        async with db() as s:
            assert not await s.scalar(
                text(
                    "SELECT count(*) FROM workbench_sessions WHERE origin='program-trial'"
                )
            )
        assert not executor.calls


async def test_trial_retains_checked_result_until_original_meter_arrives(db):
    from decimal import Decimal
    from unittest.mock import AsyncMock

    _, req, service, executor = await setup(db, "script")
    app = application(db, service)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as web:
        sample = dict(req.model_dump(mode="json"), expected={"receipt": "different"})
        response = await web.post(PATH, json=await review(web, sample))
        assert response.status_code == 200, response.text
        trial = response.json()
        key = dict(trial["source"], trial_id=trial["trial_id"])
        tid = trial["task_id"]
        async with db() as session:
            await drive_script(service(WorkbenchRepository(session)), tid)
        [cid] = executor.calls
        executor.status = AsyncMock(wraps=executor.status)
        executor.cancel = AsyncMock()
        executor.usage = AsyncMock(
            side_effect=[
                TimeoutError(),
                usage_receipt(executor.target, cid, executor.meters[cid]),
            ]
        )
        async with db() as session:
            repo = WorkbenchRepository(session)
            await service(repo).delivery.reconcile_scripts()
        # A different session must see the committed receipt, even after restart.
        async with db() as session:
            repo = WorkbenchRepository(session)
            action = await repo.capability_call(OWNER, cid)
            assert action["status"] == "succeeded"
            assert action["receipt_problem"] == "collector_unavailable:TimeoutError"
            assert action["receipt_retry_at"]
            assert set(await repo.script_budget_entries(cid)) == {"reserve"}
            await drive_script(service(repo), tid)
        executor.cancel.assert_not_awaited()
        first = (await web.get(PATH, params=key)).json()
        assert first["state"] == "succeeded" and first["actual"] == {
            "receipt": "office"
        }
        assert first["comparison"] == "different"
        assert first["amount"] is first["seconds"] is None
        assert not first["fee_confirmed"] and not first["can_stop"]

        # The executor has already discarded the original result. Only poll usage.
        executor.receipts.clear()
        async with db.begin() as session:
            await session.execute(
                text("UPDATE workbench_calls SET receipt_retry_at=NULL WHERE id=:id"),
                {"id": cid},
            )
        async with db() as session:
            repo = WorkbenchRepository(session)
            await service(repo).delivery.reconcile_scripts()
            await service(repo).delivery.reconcile_scripts()
            entries = await repo.script_budget_entries(cid)
            assert entries["consume"]["amount"] == Decimal("0.04")
            assert (
                entries["release"]["amount"] + Decimal("0.04")
                == entries["reserve"]["amount"]
            )
            assert not await repo.pending_metered_scripts()
            events = await repo.list_events(session_id=action["session_id"])
            types = [e["type"] for e in events if e["payload"].get("call_id") == cid]
            assert types.count("capability/action_completed") == 1
            assert types.count("capability/script_cost_settled") == 1
        second = (await web.get(PATH, params=key)).json()
        assert second["actual"] == first["actual"]
        assert second["comparison"] == "different"
        assert second["amount"] == "0.040000"
        executor.status.assert_awaited_once_with(OWNER, cid)
        executor.cancel.assert_awaited_once_with(OWNER, cid)
        assert executor.calls == [cid]


async def test_revision_change_at_the_same_url_never_reads_stops_or_settles_a_foreign_run(
    db,
):
    from unittest.mock import AsyncMock

    from app.domain.workbench.execution_receipts import ExecutionTarget

    _, req, service, executor = await setup(db, "script")
    async with AsyncClient(
        transport=ASGITransport(app=application(db, service)),
        base_url="http://testserver",
    ) as web:
        trial = (
            await web.post(PATH, json=await review(web, req.model_dump(mode="json")))
        ).json()
        async with db() as session:
            await drive_script(service(WorkbenchRepository(session)), trial["task_id"])
        [cid] = executor.calls
        other = AsyncMock(
            target=ExecutionTarget(endpoint=executor.url, revision="different")
        )
        async with db() as session:
            repo = WorkbenchRepository(session)
            alternate = service(repo)
            alternate.script_executor = other
            await alternate.delivery.reconcile_scripts()
            assert set(await repo.script_budget_entries(cid)) == {"reserve"}
            original = await repo.capability_call(OWNER, cid)
            assert original["status"] == "dispatching" and original["receipt_problem"]
            from app.application.workbench.script_stops import signal_stop

            await signal_stop(alternate, OWNER, original)
        assert not other.mock_calls
        from datetime import UTC, datetime, timedelta

        assert original["receipt_retry_at"] <= datetime.now(UTC) + timedelta(seconds=60)
        pin = dict(trial["source"], trial_id=trial["trial_id"])
        blocked = (await web.get(PATH, params=pin)).json()
        assert blocked["state"] == "unknown" and not blocked["can_stop"]
        assert blocked["failure"] == "unconfirmed" and blocked["amount"] is None
        stale = await web.post(
            f"{PATH}/{trial['trial_id']}/stop",
            params=trial["source"],
            json={"attempt_id": blocked["attempt_id"]},
        )
        assert stale.status_code == 409 and not other.mock_calls
        async with db.begin() as session:
            await session.execute(
                text("UPDATE workbench_calls SET receipt_retry_at=NULL WHERE id=:id"),
                {"id": cid},
            )
        async with db() as session:
            repo = WorkbenchRepository(session)
            await service(repo).delivery.reconcile_scripts()
            assert (await repo.capability_call(OWNER, cid))["status"] == "succeeded"
            assert set(await repo.script_budget_entries(cid)) == {
                "reserve",
                "consume",
                "release",
            }
        assert executor.calls == [cid]


async def test_lost_input_ack_waits_for_original_and_never_launches_again(db):
    from unittest.mock import AsyncMock

    from app.domain.workbench.capabilities import ScriptInputUnconfirmed

    _, req, service, executor = await setup(db, "script")
    send = executor.start
    executor.request_stop = AsyncMock()

    async def lose_reply(*args):
        await send(*args)
        raise ScriptInputUnconfirmed()

    executor.start = lose_reply
    async with AsyncClient(
        transport=ASGITransport(app=application(db, service)),
        base_url="http://testserver",
    ) as web:
        trial = (
            await web.post(PATH, json=await review(web, req.model_dump(mode="json")))
        ).json()
        tid = trial["task_id"]
        pin = dict(trial["source"], trial_id=trial["trial_id"])
        async with db() as session:
            await drive_script(service(WorkbenchRepository(session)), tid)
        [cid] = executor.calls
        pending = (await web.get(PATH, params=pin)).json()
        assert pending["state"] == "unknown" and not pending["can_stop"]
        assert not pending["amount"] and pending["actual"] is None
        async with db() as session:
            svc = service(WorkbenchRepository(session))
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
        received = (await web.get(PATH, params=pin)).json()
        assert (
            received["state"] == "succeeded"
            and received["trial_id"] == trial["trial_id"]
        )
        assert executor.calls == [cid]
        executor.request_stop.assert_not_awaited()
