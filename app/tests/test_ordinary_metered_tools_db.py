"""Consumer quote, explicit approval and root settlement through the ordinary API."""

import json
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from model_connection_fixture import set_reviewer
from sqlalchemy import text
from test_capabilities_db import OWNER, approval
from test_formal_instruction_trial_db import fixed_instruction_plan
from test_formal_script_execution_db import (
    Executor,
    RecordedExecutor,
    check_script_charge,
    collect_script,
    mixed_expert,
)
from test_ordinary_expert_execution_db import selected_match
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client
from test_workbench_task_runtime_db import drive

from app.application.workbench.instruction_requests import InstructionRequests
from app.application.workbench.usage_reporting import project
from app.domain.billing_usage import UsageAck
from app.domain.workbench.capabilities import CapabilityError
from app.infrastructure.workbench.issue_programs import (
    check_reported_program,
    observe_program,
)
from app.infrastructure.workbench.repository import WorkbenchRepository


@pytest.mark.parametrize(
    ("kind", "registered", "review_case"),
    [
        ("script", True, None),
        ("script", False, None),
        ("instruction", True, None),
        ("instruction", False, None),
        ("instruction", True, "pass"),
        pytest.param(
            "instruction",
            True,
            "live",
            marks=pytest.mark.skipif(
                os.getenv("RUN_CODEX_INSTRUCTION_PROBE") != "1",
                reason="requires pinned local Codex and Docker",
            ),
        ),
        ("instruction", True, "invalid_output"),
        ("instruction", True, "reused_thread"),
    ],
)
async def test_confirmed_metered_leaf(
    db, monkeypatch, kind, registered, review_case, tmp_path, make_client
):
    instruction = kind == "instruction"
    executor = (
        RecordedExecutor()
        if not instruction and os.getenv("SCRIPT_TEST_PROVISIONER_URL")
        else Executor()
    )
    if instruction:
        stack, factory, _, leaf, expert, _ = await fixed_instruction_plan(
            db, "complete", registered=registered, independent=bool(review_case)
        )
        leaves = [leaf]
        values = {"status": "awaiting review"}
    else:
        _, expert, leaves, factory, _ = await mixed_expert(
            db, "success", executor=executor, registered=registered
        )
        values = {"to": "test@example.test"}
    refs = {expert.reference, *(version.reference for version in leaves)}
    enabled = True

    def capabilities(repo):
        service = factory(repo)
        if not enabled:
            service.script_executor = None
            service.instruction_service = None
        return service

    async with (
        AsyncExitStack() as workers,
        selected_match(db, monkeypatch, expert, refs, OWNER, capabilities) as match,
    ):
        client, path, selected, runner, scoped_factory, _ = match
        if not instruction:
            # Expert matching has already used the model. Direct script execution
            # must add a program receipt without any further model call.
            async with db() as s:
                root = await WorkbenchRepository(s).get_task(path.rsplit("/", 1)[-1])
            session_url = f"/api/workbench/sessions/{root['session_id']}/usage"
            prior = (await client.get(session_url)).json()
            assert prior["calls"] == 1
        if instruction:
            stack.driver.formal = lambda repo: scoped_factory(repo).formal_sources
            runner.instructions = stack.driver
        prep = (await client.get(path + "/preparation")).json()
        bindings = {
            "expected_revision": 0,
            "model_choices": {},
            "budget_limit": "0.01",
            "review_digest": selected["review_digest"],
            "values": values,
            "materials": {},
            "accounts": {
                k: v[0]["pin"] for k, v in prep["account_options"].items() if v
            },
        }
        assert (
            await client.put(path + "/preparation", json=bindings)
        ).status_code == 200
        small = (await client.get(path + "/execution-preview?revision=1")).json()
        assert any(i["code"] == "budget_exceeded" for i in small["issues"]), small
        assert (
            await client.put(
                path + "/execution",
                json={
                    "revision": 1,
                    "resources": [
                        {"scope_id": s["resource_id"]} for s in small["steps"]
                    ],
                    "preview_digest": small["preview_digest"],
                },
            )
        ).status_code == 409
        assert (
            await client.put(
                path + "/preparation",
                json={**bindings, "expected_revision": 1, "budget_limit": "2"},
            )
        ).status_code == 200
        view = (await client.get(path + "/execution-preview?revision=2")).json()
        assert not view["dispatch_gap"] and not view["issues"], view
        quote = view["steps"][0 if instruction else 1]["quote"]
        assert Decimal(quote["maximum"]) > 0
        if instruction:
            assert quote["fields"] == ["status"] and quote["destination"].endswith(
                "/responses"
            )
        else:
            assert quote["payment"] == "budget"
            assert Decimal(quote["per_container_second"]) == Decimal("0.01")
        if review_case:
            review = view["steps"][1]
            assert review["independent_review_of"] == "first"
            assert review["from_outputs"] == {
                "status": {"step": ["first"], "output": "summary"}
            }
        if review_case == "pass":
            async with db() as session, session.begin():
                await set_reviewer(
                    WorkbenchRepository(session),
                    OWNER,
                    {
                        "provider": quote["provider"],
                        "model": "unloaded-model",
                        "credential_id": str(stack.cred["id"]),
                    },
                )
            unavailable = (
                await client.get(path + "/execution-preview?revision=2")
            ).json()
            assert any(issue["path"] == ["second"] for issue in unavailable["issues"])
            assert (
                await client.put(
                    path + "/execution",
                    json={
                        "revision": 2,
                        "resources": [
                            {"scope_id": s["resource_id"]} for s in view["steps"]
                        ],
                        "preview_digest": view["preview_digest"],
                    },
                )
            ).status_code == 409
            async with db() as session, session.begin():
                await set_reviewer(WorkbenchRepository(session), OWNER, None)
        body = {
            "revision": 2,
            "resources": [{"scope_id": s["resource_id"]} for s in view["steps"]],
            "preview_digest": view["preview_digest"],
        }
        enabled = False
        disabled = (await client.get(path + "/execution-preview?revision=2")).json()
        assert any(i["code"] == "driver_unavailable" for i in disabled["issues"])
        assert (await client.put(path + "/execution", json=body)).status_code == 409
        enabled = True
        if instruction:
            current_quote = InstructionRequests.account_quote

            async def changed_quote(service, owner, session, currency, **kwargs):
                route = await current_quote(service, owner, session, currency, **kwargs)
                return {**route, "as_of": "different tariff revision"}

            with monkeypatch.context() as changed:
                changed.setattr(InstructionRequests, "account_quote", changed_quote)
                refused = await client.put(path + "/execution", json=body)
                assert refused.status_code == 409, refused.text
        response = await client.put(path + "/execution", json=body)
        assert response.status_code == 200, response.text
        task = response.json()["task_id"]
        if not registered:
            from app.application.workbench.skill_changes import preview

            source = leaves[0 if instruction else 1].draft.source
            async with db() as session:
                caps = scoped_factory(WorkbenchRepository(session))
                impact, _, _ = await preview(
                    caps, OWNER, str(source.asset_id), "disable"
                )
            assert [use.step for use in impact.uses] == (
                ["first", "second"] if instruction else ["calculate"]
            )
            for use in impact.uses:
                assert str(use.task_id) == task and use.call_id is None
                assert use.asset_id == source.asset_id and use.status == "pinned"
        if instruction:
            stack.units.task = task
            if not registered:
                stack.units.reported_model = "provider-snapshot-1"
            already_sent = len(stack.provider_requests)
        executor.calls.clear()
        private_files = {}
        early = None
        for i, step in enumerate(view["steps"]):
            await drive(runner)
            async with db() as session:
                repo = WorkbenchRepository(session)
                attempt = (await repo.list_attempts(task))[-1]
                call = await repo.capability_call(
                    OWNER, attempt["refs"]["capability_call_id"]
                )
            assert call["status"] == "awaiting_approval", call
            if not instruction and registered and step["kind"].endswith("_script"):
                async with db() as session:
                    observed = await observe_program(
                        session, OWNER, task, attempt["id"]
                    )
                    assert observed and observed.receipt.origin == "method"
                    assert observed.receipt.result == "not_sent"
                    assert observed.receipt.python is None
                    report = SimpleNamespace(
                        task_id=task,
                        owner_id=OWNER,
                        closed_at=None,
                        facts={
                            "program_scope": observed.scope,
                            "execution": {
                                "program": observed.receipt.model_dump(mode="json")
                            },
                        },
                    )
                    check = await check_reported_program(session, report)
                    assert check and check.access == "method"
            if instruction:
                assert len(stack.provider_requests) == already_sent + i
                message = stack.wire["input"][0]["content"][0]
                job = json.loads(message["text"])
                job["arguments"] = call["detail"]["arguments"]
                job.pop("phase", None)
                if review_case and i == 1:
                    job["phase"] = "review"
                message["text"] = json.dumps(job)
                stack.units.uid, stack.units.worker = str(uuid4()), str(uuid4())
                if review_case:
                    stack.units.thread = (
                        "shared"
                        if review_case == "reused_thread"
                        else "ordinary-" + str(i)
                    )
                    if review_case == "invalid_output":
                        stack.units.result = {"summary": 42}
            result = await client.post(
                f"/api/workbench/capability-calls/{call['id']}/decision",
                json=approval(call).model_dump(mode="json"),
            )
            assert result.status_code == 200, result.text
            if instruction:
                public_quote = result.json()["detail"]["instruction_quote"]
                assert set(public_quote) == {
                    "provider",
                    "model",
                    "destination",
                    "maximum",
                    "currency",
                }
                assert public_quote["destination"] == quote["destination"]
                if i == 0:
                    refs.remove(leaf.reference)
                    async with stack.host() as svc:
                        svc.formal = scoped_factory(svc.repo).formal_sources
                        with pytest.raises(
                            CapabilityError, match="qualification changed"
                        ):
                            await svc.claim(
                                OWNER,
                                task,
                                str(attempt["id"]),
                                caller="formal-expert",
                                credential_id=stack.cred["id"],
                                turn_id="turn-a",
                                body=stack.wire,
                            )
                        checked = await svc.repo.get_attempt(str(attempt["id"]))
                        assert "instruction_request" not in checked["refs"]
                    refs.add(leaf.reference)
                if review_case == "live":
                    from test_instruction_runner_codex import real_ordinary_round

                    capture = await real_ordinary_round(
                        db,
                        make_client.app,
                        monkeypatch,
                        tmp_path / str(i),
                        stack,
                        scoped_factory,
                        task,
                        i + 1,
                        peers=private_files,
                        cleanup=workers,
                    )
                    stack.provider_requests.append(capture)
                else:
                    await drive(runner)
                    await drive(runner)
                if review_case == "reused_thread" and i == 1:
                    await drive(runner)
                    async with db() as session:
                        repo = WorkbenchRepository(session)
                        failed = await repo.get_task(task)
                        assert failed["state"] == "FAILED"
                        producer, reviewer = await repo.list_attempts(task)
                        assert "instruction_request" not in reviewer["refs"]
                        assert Decimal(failed["budget"]["reserved"]) == 0
                        assert Decimal(failed["budget"]["used"]) == Decimal(
                            producer["refs"]["instruction_usage"]["amount"]
                        )
                    assert len(stack.provider_requests) == already_sent + 1
                    return
                if review_case == "invalid_output":
                    await drive(runner)
                    async with db() as session:
                        repo = WorkbenchRepository(session)
                        failed = await repo.get_task(task)
                        assert failed["state"] == "FAILED"
                        (producer,) = await repo.list_attempts(task)
                        assert producer["step_id"] == "first"
                        assert Decimal(failed["budget"]["reserved"]) == 0
                        assert Decimal(failed["budget"]["used"]) == Decimal(
                            producer["refs"]["instruction_usage"]["amount"]
                        )
                    assert len(stack.provider_requests) == already_sent + 1
                    return
                if review_case in ("pass", "live") and i == 1:
                    from app.domain.workbench.instruction_requests import (
                        leaf_responses_body,
                    )

                    outgoing = stack.provider_requests[-1]
                    assert outgoing == leaf_responses_body(
                        {
                            "input": job,
                            "output_schema": stack.wire["text"]["format"]["schema"],
                        },
                        quote["model"],
                        outgoing["max_output_tokens"],
                    )
                    assert json.loads(outgoing["input"][-1]["content"][0]["text"])[
                        "arguments"
                    ] == {"status": "ready"}
                    async with db() as session:
                        first, second = await WorkbenchRepository(
                            session
                        ).list_attempts(task)
                        assert second["refs"]["independent_review"][
                            "attempt_id"
                        ] == str(first["id"])
                        assert (
                            second["refs"]["input_bindings"][0]["id"]
                            == first["output_artifacts"][0]["id"]
                        )
            elif step["kind"].endswith("_script"):
                await collect_script(db, scoped_factory)
                assert executor.calls == [call["id"]]
                if registered:
                    async with db() as session:
                        checked = await check_reported_program(session, report)
                        assert checked and checked.receipt.result == "succeeded"
                        assert checked.receipt.call_id == observed.receipt.call_id
                        assert (
                            report.facts["execution"]["program"]["result"] == "not_sent"
                        )
                        assert checked.access == "method"

                        async def missing_pin(*args, **kwargs):
                            return None

                        with monkeypatch.context() as m:
                            m.setattr(
                                WorkbenchRepository, "formal_method_by_pin", missing_pin
                            )
                            changed = await check_reported_program(session, report)
                            assert changed and changed.access == "unverified"
                assert (await client.get(path)).json()["execution_state"] != "SUCCEEDED"
                early = await account_before_delivery(
                    db, client, call["id"], session_url, prior
                )
                assert early["attempt_id"] == str(attempt["id"])
                assert early["step"] == attempt["step_id"]
        await drive(runner)
        delivery = (await client.get(path)).json()
        assert delivery["execution_state"] == "SUCCEEDED", delivery
        assert list(delivery["delivery"].values()) == [
            "ready" if instruction else "test@example.test"
        ]
        if review_case in ("pass", "live"):
            from expert_duty_support import verify_period

            await verify_period(
                db, monkeypatch, client, path, delivery, expert.reference, refs
            )
        async with db() as session:
            repo = WorkbenchRepository(session)
            budget = (await repo.get_task(task))["budget"]
            rows = (
                await session.execute(
                    text("""
                SELECT * FROM workbench_usage_outbox
                WHERE fact->>'task'=:task AND fact->>'kind'=:kind
            """),
                    dict(task=str(task), kind=kind),
                )
            ).mappings()
            bills = [
                project(dict(**r, issuer="https://identity.test", subject="owner"))
                for r in rows
            ]
            assert bills and all(
                str(r.task) == str(task) and r.source == "knowbench" for r in bills
            )
            estimates = []
            for r in bills:
                assert r.meter.estimate is not None
                estimates.append(Decimal(r.meter.estimate))
            if instruction:
                for bill in bills:
                    ack = UsageAck(
                        reference=bill.reference,
                        evidence=bill.evidence,
                        recorded=datetime.now(UTC),
                        nature="provider_estimate",
                        amount=bill.meter.estimate,
                    )
                    await session.execute(
                        text(
                            """UPDATE workbench_usage_outbox SET ack=cast(:ack AS jsonb),next_check=null WHERE ref=:id AND ack IS NULL"""
                        ),
                        dict(ack=ack.model_dump_json(), id=bill.reference),
                    )
            await check_step_receipts(
                repo, task, expect_reported=instruction and not registered
            )
            assert sum(estimates) == Decimal(budget["used"])
            assert Decimal(budget["reserved"]) == 0
            if instruction:
                amounts = [
                    Decimal(a["refs"]["instruction_usage"]["amount"])
                    for a in await repo.list_attempts(task)
                ]
                assert len(stack.provider_requests) == already_sent + 2
                assert Decimal(budget["used"]) == sum(amounts) > 0
            else:
                (call_id,) = executor.calls
                charge = (await repo.script_budget_entries(call_id))["consume"]
                evidence = charge["script_evidence"]
                assert evidence["meter"]["run_id"] == call_id
                check_script_charge(charge)
                assert Decimal(budget["used"]) == charge["amount"] > 0

        if not instruction:
            [bill] = bills
            url = f"/api/workbench/sessions/{bill.session}/usage"
            assert url == session_url
            assert early is not None
            assert early["receipt"]["reference"] == str(bill.reference)
            result = (await client.get(url)).json()
            assert result["pending_receipts"] == prior["pending_receipts"]
            assert result["calls"] == prior["calls"]
            [receipt] = result["receipts"]
            assert (
                receipt["reference"] == str(bill.reference)
                and receipt["kind"] == "script"
            )
            detail = (
                await client.get("/api/workbench/usage/" + receipt["reference"])
            ).json()
            assert (
                detail["attempt_id"] == str(bill.attempt)
                and detail["step"] == bill.step
            )
            assert detail["execution"]["path"] == "program"
            assert detail["execution"]["source_id"] == early["execution"]["source_id"]
            assert detail["execution"]["receipts"] == [receipt]
            assert executor.calls == [str(bill.reference)]


async def check_step_receipts(repo, task_id, *, expect_reported):
    from app.application.workbench.resource_history import detail, history
    from app.domain.workbench.resource_history import UsageFilters

    records = (
        await history(repo, OWNER, UsageFilters.model_validate({"task_id": task_id}))
    ).items
    calls = {
        str(c["id"]): c
        for c in await repo.list_task_calls(OWNER, task_id)
        if c["kind"] == "tool"
    }
    assert calls and {str(r.record_id) for r in records} == set(calls)
    charges = {
        row["attempt_id"]: row["id"]
        for row in await repo.ledger_list(task_id)
        if row["entry"] == "consume"
    }
    for record in records:
        evidence = await detail(repo, OWNER, record.record_id)
        call = calls[str(record.record_id)]
        kind = call["detail"]["execution_kind"]
        assert str(record.attempt_id) == call["attempt_id"]
        assert record.scene == evidence.scene == "expert"
        assert record.status == evidence.status == "succeeded"
        if kind == "formal_instruction":
            attempt = await repo.get_attempt(str(call["attempt_id"]))
            assert record.resource == "skill"
            assert record.mode == evidence.mode == "codex"
            assert evidence.turn_id == attempt["refs"]["instruction_usage"]["turn_id"]
            refs = attempt["refs"]
            assert evidence.model == refs["instruction_usage"].get("model")
            if expect_reported:
                assert evidence.model == "provider-snapshot-1" != attempt["model"]
            assert evidence.fee == record.fee == "task"
            assert not evidence.billing_pending
            assert [r.reference for r in evidence.billing_receipts] == [
                record.attempt_id
            ]
            [origin] = await repo.usage_origins(OWNER, reference=str(record.attempt_id))
            assert origin["ref"] == record.attempt_id
            assert evidence.cost_receipts == [charges[record.attempt_id]]
            # Mismatched call or provider turn cannot borrow a sibling's receipt.
            for broken in (
                {**refs, "capability_call_id": str(uuid4())},
                {
                    **refs,
                    "instruction_usage": {
                        **refs["instruction_usage"],
                        "turn_id": "different-turn",
                    },
                },
                {k: v for k, v in refs.items() if k != "instruction_usage"},
            ):
                async with repo.session.begin_nested() as savepoint:
                    await repo.session.execute(
                        text(
                            "UPDATE workbench_attempts SET refs=CAST(:refs AS jsonb) WHERE id=:attempt"
                        ),
                        {"refs": json.dumps(broken), "attempt": record.attempt_id},
                    )
                    unmatched = await detail(repo, OWNER, record.record_id)
                    assert unmatched.mode == "codex"
                    assert unmatched.billing_pending and not unmatched.billing_receipts
                    assert unmatched.turn_id is None and unmatched.model is None
                    assert (
                        unmatched.fee == "unconfirmed" and not unmatched.cost_receipts
                    )
                    await savepoint.rollback()
        else:
            assert record.mode == evidence.mode == "direct"
            assert evidence.turn_id is None and evidence.model is None
            if kind == "formal_script":
                assert record.resource == "program"
                assert evidence.fee == record.fee == "confirmed"
                assert [r.reference for r in evidence.billing_receipts] == [
                    record.record_id
                ]
                assert evidence.cost_receipts == [charges[record.attempt_id]]


async def account_before_delivery(db, client, call_id, session_url, prior):
    async with db() as s:
        row = (
            (
                await s.execute(
                    text("SELECT * FROM workbench_usage_outbox WHERE ref=:call"),
                    dict(call=call_id),
                )
            )
            .mappings()
            .one()
        )
        bill = project(dict(**row, issuer="https://identity.test", subject="owner"))
    url = f"/api/workbench/sessions/{bill.session}/usage"
    summary = (await client.get(url)).json()
    assert url == session_url
    assert summary["calls"] == prior["calls"]
    assert summary["pending_receipts"] == prior["pending_receipts"] + 1
    assert summary["receipts"] == []
    ack = UsageAck(
        reference=bill.reference,
        evidence=bill.evidence,
        recorded=datetime.now(UTC),
        nature="runtime_estimate",
        amount=bill.meter.estimate,
    )
    async with db() as s, s.begin():
        await s.execute(
            text("""
            update workbench_usage_outbox set ack=cast(:ack as jsonb),next_check=null,
                attempts=attempts+1 where ref=:ref
        """),
            dict(ref=bill.reference, ack=ack.model_dump_json()),
        )
    origin = (await client.get("/api/workbench/usage/" + str(call_id))).json()
    assert origin["execution"]["path"] == "program"
    return origin
