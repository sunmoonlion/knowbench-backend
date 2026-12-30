"""Run the frozen comparison from an actual author trial through an ordinary delivery."""

import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from functools import partial
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from formal_plan_support import freeze, plan_request
from model_connection_fixture import disable_model, register_model, set_reviewer
from sqlalchemy import text
from test_capabilities_db import Remote, approval
from test_formal_execution_db import approve, settle, status
from test_formal_instruction_trial_db import AuthorTrial
from test_instruction_requests_db import BILL, PRICES, ROUTE
from test_instruction_runner_db import drive as drive_trial
from test_instruction_runner_db import stack
from test_ordinary_expert_execution_db import selected_match
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client
from test_workbench_task_runtime_db import drive

from app.application.workbench.capabilities import Capabilities
from app.application.workbench.execution_evidence import execution_evidence
from app.application.workbench.formal_execution import FormalExecution
from app.application.workbench.formal_test_runs import FormalExecutions
from app.application.workbench.instruction_requests import (
    InstructionRequests,
    record_instruction_receipt,
)
from app.application.workbench.reviewer_choices import ReviewerChoices
from app.application.workbench.test_runs import KnowbotTestConductor
from app.bootstrap.workbench import workbench_stores
from app.domain.workbench.errors import IdempotencyConflict
from app.domain.workbench.review_routes import ReviewGrant, ReviewRoute
from app.infrastructure.workbench.repository import WorkbenchRepository


async def setup_review(db, *, max_reworks=0, dual=False):
    trial = AuthorTrial()
    s = await stack(db, author_trial=trial.start, registered=True, review_fixture=True)
    s.units.ready = True
    await drive_trial(s)
    leaf = await trial.finish(db)
    assert leaf is not None
    cipher = Fernet(Fernet.generate_key())
    alternate = replace(
        ROUTE,
        model="review-model",
        provider="alternate",
        base_url="https://review.example.test/v1",
    )
    async with db() as session, session.begin():
        repo = WorkbenchRepository(session)
        await session.execute(
            text("UPDATE workbench_credentials SET ciphertext=:key WHERE id=:id"),
            {"id": s.cred["id"], "key": cipher.encrypt(b"fixture-primary").decode()},
        )
        cred = await register_model(
            repo,
            owner_actor_id=OWNER,
            provider=alternate.provider,
            base_url=alternate.base_url,
            model_names=[alternate.model, "review-replacement"],
            cipher=cipher,
            secret="fixture-b",
            sandbox_id=s.cred["sandbox_id"],
        )
        pin = {
            "provider": alternate.provider,
            "model": alternate.model,
            "credential_id": str(cred["id"]),
        }
        await set_reviewer(repo, OWNER, pin)
    replacement = replace(alternate, model="review-replacement")
    policy = ReviewerChoices(
        tuple(
            ReviewRoute(provider=r.provider, model=r.model, family=f)
            for r, f in (
                (ROUTE, "primary"),
                (alternate, "review"),
                (replacement, "review"),
            )
        ),
        tuple(
            ReviewGrant.model_validate(
                {**pin, "model": r.model, "base_url": r.base_url}
            )
            for r in (alternate, replacement)
        ),
        (ROUTE, alternate, replacement),
        PRICES,
        ROUTE.provider,
        ROUTE.model,
        ROUTE.base_url,
    )
    route = partial(
        InstructionRequests.for_account,
        routes=(ROUTE, alternate, replacement),
        provider=ROUTE.provider,
        model=ROUTE.model,
        prices=PRICES,
        default_url=ROUTE.base_url,
    )

    def factory(repo):
        caps = Capabilities(repo, Remote(), instruction_service=route)
        caps.formal_sources = trial.factory(repo).formal_sources
        caps.formal_sources.review_policy = policy
        return caps

    s.driver.formal = lambda repo: factory(repo).formal_sources
    s.driver.credential_cipher = cipher
    s.units.review_fixture = True
    conductor = KnowbotTestConductor(workbench_stores(db), formal_capabilities=factory)
    driver = FormalExecution(workbench_stores(db), factory, instructions=s.driver)
    case = trial.request.execution.suite.cases[0].model_dump(mode="json")
    case["input"]["values"] = {"status": "approved source"}
    if dual:
        case["input"]["values"]["other"] = "separate source"
    req = plan_request(
        trial.request, leaf, case, input_name="status", output_name="summary"
    )
    doc = req.model_dump(mode="json", by_alias=True)
    graph = doc["draft"]["definition"]["procedure"]
    review = next(step for step in graph["steps"] if step["id"] == "second")
    review["inputs"]["assessment"]["binding"] = {
        "source": "step",
        "step": "first",
        "output": "assessment",
    }
    graph.update(
        max_steps=12,
        max_expansions=13,
        collaboration={
            "first": {"isolation_group": "author"},
            "second": {
                "isolation_group": "reviewer",
                "review_requirements": {"first": "different_model_family"},
                "handoff_from": ["first"],
                "comparison": {
                    "assessment_output": "assessment",
                    "max_reworks": max_reworks,
                },
            },
        },
    )
    if dual:
        first = next(x for x in graph["steps"] if x["id"] == "first")
        other = {**deepcopy(first), "id": "independent"}
        other["inputs"]["status"]["binding"]["name"] = "other"
        graph["steps"].append(other)
        roles = graph["collaboration"]
        roles["independent"] = {"isolation_group": "another"}
        roles["second"].pop("comparison")
        roles["second"]["review_requirements"]["independent"] = "different_model_family"
        roles["second"]["handoff_from"].append("independent")
        review["depends_on"].append("independent")
        review["inputs"]["assessment"]["binding"].update(
            step="independent", output="summary"
        )
    req = type(req).model_validate(doc)
    async with s.host() as svc:
        from trial_model_fixture import approve_models

        service = FormalExecutions(svc.repo, factory(svc.repo))
        req = await approve_models(service, req)
        await service.accept(req, caller="knowlab")
    await conductor.advance(str(req.run_id))
    return s, factory, leaf, req, driver, conductor


async def wire(
    db,
    s,
    factory,
    task,
    attempt,
    caller,
    phase,
    *,
    bad_receipt=False,
    needs_rework=False,
):
    s.units.task = task
    s.units.uid, s.units.worker, s.units.thread = map(str, (uuid4(), uuid4(), uuid4()))
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = await factory(repo).instruction_service(
            factory(repo).formal_sources, OWNER
        )
        grants = (
            await svc.formal.registry.task_grants(task, owner=OWNER)
            if caller == "formal-expert"
            else None
        )
        quote, job = await svc.authority(
            OWNER, await repo.get_task(task), caller, grants=grants
        )
    s.wire["input"][0]["content"][0]["text"] = json.dumps(job["input"])
    s.wire["text"]["format"]["schema"] = job["output_schema"]
    s.wire["model"] = quote["model"]
    s.units.reported_model = "unapproved-model" if bad_receipt else quote["model"]
    async with db() as session:
        row = await WorkbenchRepository(session).get_attempt(attempt)
        dispatch = row["refs"]["agent_dispatch"]
        review = phase in ("blind", "comparison", "join")
        assert dispatch["ai_role"] == ("reviewer" if review else "executor")
        expected_phase = {"join": "review", "producer": None, "independent": None}.get(
            phase, phase
        )
        assert dispatch.get("role_phase") == expected_phase
        previous = [
            a["refs"]["agent_dispatch"]
            for a in await WorkbenchRepository(session).list_attempts(task)
            if str(a["id"]) != str(attempt)
        ]
        if previous:
            first = previous[0]["participant_id"]
            if review or phase == "independent":
                assert dispatch["participant_id"] != first
            if phase == "revision":
                assert dispatch["participant_id"] == first
            if phase == "comparison":
                blind = next(a for a in previous if a.get("role_phase") == "blind")
                assert blind["participant_id"] == dispatch["participant_id"]
    args = job["input"]["arguments"]
    if phase in ("producer", "revision"):
        if phase == "revision":
            assert (
                args["prior_summary"] == "checked work"
                and args["feedback_summary"] == "ready"
                and args["feedback_needs_rework"] is True
            )
        s.units.result = {"summary": "checked work", "assessment": "author-only"}
    elif phase == "independent":
        assert args == {"status": "separate source"}
        s.units.result = {
            "summary": "independent findings",
            "assessment": "second private assessment",
        }
    elif phase == "join":
        assert args == {"status": "checked work", "assessment": "independent findings"}
        assert "author-only" not in json.dumps(
            job
        ) and "second private assessment" not in json.dumps(job)
        s.units.result = {"summary": "ready"}
    elif phase == "blind":
        assert "author-only" not in json.dumps(job) and set(args) == {"status"}
        s.units.result = {"summary": "sealed findings"}
    else:
        assert (
            args["assessment"] == "author-only"
            and args["finding_summary"] == "sealed findings"
        )
        s.units.result = {"summary": "ready", "needs_rework": needs_rework}
    await s.driver.drive(task, leaf_attempt_id=attempt)
    assert s.provider_requests[-1]["model"] == quote["model"]
    from app.domain.workbench.ai_roles import resolve_role

    duty = resolve_role(dispatch["ai_role"], dispatch["role_version"])
    assert s.provider_requests[-1]["input"][0]["content"][0]["text"].startswith(
        duty.instruction
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "pass",
        "reviewer_only",
        "revoked_before_dispatch",
        "wrong_model",
        "changed_route",
        "two_reworks",
        "stop",
        "budget",
        "low_limit",
        "no_route",
        "bad_blind",
        "two_sources",
    ],
)
async def test_author_strict_then_ordinary_cross_family(
    db, monkeypatch, make_client, scenario
):
    dual = scenario == "two_sources"
    initial_phases = (
        ["producer", "independent", "join"]
        if dual
        else ["producer", "blind", "comparison"]
    )
    bad_receipt = scenario == "wrong_model"
    rework = scenario in (
        "two_reworks",
        "changed_route",
        "stop",
        "budget",
        "low_limit",
        "no_route",
    )
    s, factory, leaf, req, driver, conductor = await setup_review(
        db, max_reworks=2 if rework else 0, dual=dual
    )
    for phase in initial_phases:
        run = await status(db, req, factory)
        task = run["cases"][0]["task_id"]
        assert len(run["actions"]) == 1, run
        await approve(db, req, factory, run)
        async with db() as session:
            attempt = (await WorkbenchRepository(session).get_task(task))[
                "active_attempt_id"
            ]
        await wire(db, s, factory, task, str(attempt), "knowlab", phase)
        await driver.drive(task)
        await conductor.advance(str(req.run_id))
    await settle(conductor, req)
    run = await status(db, req, factory)
    assert run["status"] == "passed", run
    expert = freeze(req, run)
    async with db() as session:
        await factory(WorkbenchRepository(session)).formal_sources.register(
            expert, caller="knowlab"
        )
    qualified = set((expert.reference, leaf.reference))
    async with selected_match(
        db, monkeypatch, expert, qualified, OWNER, factory
    ) as match:
        client, path, selected, runner, scoped, _ = match
        runner.instructions = s.driver
        s.driver.formal = lambda repo: scoped(repo).formal_sources
        previous = len(s.provider_requests)
        preparation = {
            "expected_revision": 0,
            "review_digest": selected["review_digest"],
            "model_choices": {},
            "budget_limit": "0.15"
            if scenario == "low_limit"
            else "3"
            if scenario == "revoked_before_dispatch"
            else "2",
            "values": {
                "status": "approved source",
                **({"other": "separate source"} if dual else {}),
            },
            "accounts": {},
            "materials": {},
        }
        override = scenario in ("reviewer_only", "revoked_before_dispatch")
        if override:
            async with db() as session:
                prefs = await WorkbenchRepository(session).get_prefs(OWNER)
            drop = {k: v for k, v in preparation.items() if k != "model_choices"}
            assert (
                await client.put(path + "/preparation", json=drop)
            ).status_code == 422
            same_family = {"credential_id": str(s.cred["id"]), "model": ROUTE.model}
            bad = {**preparation, "model_choices": {"reviewer": same_family}}
            assert (
                await client.put(path + "/preparation", json=bad)
            ).status_code == 409
            assert (await client.get(path + "/preparation")).json()["revision"] == 0
            preparation["model_choices"] = {
                "reviewer": {
                    "model": "review-replacement",
                    "credential_id": prefs["reviewer"]["credential_id"],
                }
            }
        prep = await client.put(path + "/preparation", json=preparation)
        assert prep.status_code == 200, prep.text
        preview = (await client.get(path + "/execution-preview?revision=1")).json()
        assert len(s.provider_requests) == previous
        review_model = "review-replacement" if override else "review-model"
        if override:
            assert [r["role"] for r in preview["model_rows"]] == [
                "executor",
                "reviewer",
            ]
            assert [r["source"] for r in preview["model_rows"]] == ["default", "task"]
            assert preview["model_rows"][1]["inherited"]["model"] == "review-model"
            assert "fixture-primary" not in str(preview) and "fixture-b" not in str(
                preview
            )
        if scenario == "low_limit":
            work = preview["work_budget"]
            assert work["exceeds"]
            assert Decimal(work["required"]) > Decimal(work["available"])
            assert any(x["code"] == "budget_exceeded" for x in preview["issues"])
            assert (
                await client.put(
                    path + "/execution",
                    json=dict(
                        revision=1,
                        resources=[dict(scope_id="sha256:" + "a" * 64)],
                        preview_digest=preview["preview_digest"],
                    ),
                )
            ).status_code == 409
            assert "execution" not in (await client.get(path)).json()
            assert len(s.provider_requests) == previous
            return
        assert not preview["issues"], preview
        assert [step["quote"]["model"] for step in preview["steps"]] == [
            ROUTE.model,
            ROUTE.model if dual else review_model,
            review_model,
        ]
        submit = dict(
            revision=1,
            resources=[{"scope_id": step["resource_id"]} for step in preview["steps"]],
            preview_digest=preview["preview_digest"],
        )
        if scenario == "revoked_before_dispatch":
            assert preview["work_budget"]["increase"]
            assert (
                await client.put(path + "/execution", json=submit)
            ).status_code == 409
            assert "execution" not in (await client.get(path)).json()
            submit["approved_increase"] = preview["preview_digest"]
        confirmed = await client.put(path + "/execution", json=submit)
        assert confirmed.status_code == 200, confirmed.text
        task = confirmed.json()["task_id"]
        if override:
            async with db() as session, session.begin():
                repo = WorkbenchRepository(session)
                from uuid import UUID

                from app.application.workbench.expert_desk import ExpertDesk

                sheet = (await ExpertDesk(repo).steps(task, owner_actor_id=OWNER))[
                    "task"
                ]
                rows = {r["role"]: r for r in sheet["confirmed_models"]}
                assert (
                    rows["reviewer"]["source"] == "task"
                    and rows["reviewer"]["model"] == "review-replacement"
                )
                assert all("credential_id" not in r for r in rows.values())
                for pin in preview["task_models"].values():
                    impact = await repo.connection_impact(
                        OWNER, UUID(pin["credential_id"])
                    )
                    assert [str(k) for k in impact["tasks"]] == [task]
                assert (await repo.get_prefs(OWNER)) == prefs
                await set_reviewer(repo, OWNER, None)

        async def inspect_attempts():
            async with db() as session:
                repo = WorkbenchRepository(session)
                events = await repo.list_task_events(task, types=("attempt/opened",))
                rows = []
                for event in events:
                    data = await execution_evidence(
                        repo, str(event["session_id"]), str(event["id"]), OWNER
                    )
                    assert data.model_source == "provider"
                    assert data.operation_status == "succeeded"
                    assert data.reported_tokens == 2
                    assert not any(
                        k in data.model_dump_json()
                        for k in (
                            "credential_id",
                            "response_id",
                            "review_member",
                            "instruction_gateway",
                            "thread_id",
                            "participant_id",
                        )
                    )
                    rows.append(data)
                return rows

        initial = len(s.provider_requests)
        if scenario == "revoked_before_dispatch":
            async with db() as session, session.begin():
                repo = WorkbenchRepository(session)
                await disable_model(
                    repo, OWNER, preview["task_models"]["reviewer"]["credential_id"]
                )
            await drive(runner)
            async with db() as session:
                repo = WorkbenchRepository(session)
                assert (await repo.get_task(task))["state"] == "FAILED"
                assert not await repo.list_attempts(task)
                assert not await repo.ledger_list(task)
                scope = await repo.commission_budget(task)
                assert (
                    scope.members >= 2
                    and scope.held == 0
                    and scope.decision == "confirmed"
                )
                assert len(s.provider_requests) == initial
            return
        phases = initial_phases.copy()
        if rework and scenario not in ("budget", "no_route"):
            phases += ["revision", "blind", "comparison"] * (
                1 if scenario == "changed_route" else 2
            )

        async def adjudicate(kind, choice):
            async with db() as session:
                repo = WorkbenchRepository(session)
                row = await repo.get_task(task)
                assert row["state"] == "WAITING", row["state"]
                iid = str(row["active_interaction_id"])
                it = await repo.get_interaction(iid)
                assert it["kind"] == kind, it["prompt"]
                events = await repo.list_task_events(
                    task, types=("interaction/opened",)
                )
                token = next(
                    e["payload"]["token"]
                    for e in events
                    if e["payload"]["interaction_id"] == iid
                )
            view = await client.get(f"/api/workbench/interactions/{iid}")
            assert view.status_code == 200, view.text
            assert (
                view.json()["interaction"]["subject"]["digest"] == it["subject_digest"]
            )
            url = f"/api/workbench/interactions/{iid}/respond"
            payload = {
                "decision": choice,
                "target_state_version": view.json()["interaction"][
                    "target_state_version"
                ],
                "token": token,
                "subject_digest": it["subject_digest"],
            }
            assert (
                await client.post(url, json={**payload, "subject_digest": "0" * 64})
            ).status_code == 409
            response = await client.post(url, json=payload)
            assert response.status_code == 200, response.text
            assert (await client.post(url, json=payload)).status_code == 409

        for index, phase in enumerate(phases):
            await drive(runner)
            async with db() as session:
                repo = WorkbenchRepository(session)
                attempt = (await repo.list_attempts(task))[-1]
                call = await repo.capability_call(
                    OWNER, attempt["refs"]["capability_call_id"]
                )
                svc = scoped(repo)
                from app.application.workbench.artifact_read_authority import (
                    ArtifactConsent,
                )

                body = approval(call)
                read = call["detail"].get("artifact_read")
                if read:
                    from datetime import UTC, datetime, timedelta

                    body = body.model_copy(
                        update={
                            "artifact_consent": ArtifactConsent(
                                scope_digest=read["scope_digest"],
                                expires_at=datetime.now(UTC) + timedelta(hours=1),
                            )
                        }
                    )
                await svc.actions.decide(OWNER, call["id"], body)
            if scenario == "pass" and phase == "comparison":

                async def reject_reused_receipt():
                    async with db() as other:
                        check = WorkbenchRepository(other)
                        _, blind, current = await check.list_attempts(task)
                        claim = current["refs"]["instruction_request"]
                        for bad in (
                            " ",
                            blind["refs"]["instruction_usage"]["response_id"],
                        ):
                            with pytest.raises(IdempotencyConflict):
                                await record_instruction_receipt(
                                    check,
                                    OWNER,
                                    task,
                                    str(current["id"]),
                                    turn_id=claim["turn_id"],
                                    response_id=bad,
                                    usage=BILL,
                                    reported_model="review-model",
                                )
                        untouched = await check.get_attempt(str(current["id"]))
                        assert "instruction_usage" not in untouched["refs"]
                        assert not any(
                            str(row["attempt_id"]) == str(current["id"])
                            and row["entry"] == "consume"
                            for row in await check.ledger_list(task)
                        )
                        s.units.after_claim = None

                s.units.after_claim = reject_reused_receipt
            await wire(
                db,
                s,
                scoped,
                task,
                str(attempt["id"]),
                "formal-expert",
                phase,
                bad_receipt=(bad_receipt and phase == "producer")
                or (scenario == "bad_blind" and phase == "blind"),
                needs_rework=rework and (scenario != "changed_route" or index == 2),
            )
            if scenario == "pass" and phase == "comparison":
                assert s.units.after_claim is None
            if scenario == "changed_route" and index == 2:
                async with db() as session, session.begin():
                    repo = WorkbenchRepository(session)
                    old = (await repo.get_prefs(OWNER))["reviewer"]
                    await set_reviewer(
                        repo, OWNER, {**old, "model": "review-replacement"}
                    )
                await drive(runner)
                assert len(s.provider_requests) == initial + 3
                await adjudicate("review_route_confirmation", "confirm_route")
            if scenario == "budget" and index == 2:
                # A late pending expense on the matching task reduces the
                # aggregate, even with enough remaining in the execution task.
                async with db() as session, session.begin():
                    repo = WorkbenchRepository(session)
                    parent = preview["work_budget"]["id"]
                    row = await repo.get_task(parent, for_update=True)
                    held = Decimal("1.96") - Decimal(row["budget"]["used"])
                    assert held > 0
                    await repo.ledger_append(
                        task_id=parent, attempt_id=None, entry="reserve", amount=held
                    )
                    await repo.cas_task(
                        parent,
                        expected_version=row["state_version"],
                        budget={**row["budget"], "reserved": str(held)},
                    )
            if scenario == "no_route" and index == 2:
                async with db() as session, session.begin():
                    repo = WorkbenchRepository(session)
                    old = (await repo.get_prefs(OWNER))["reviewer"]
                    await set_reviewer(repo, OWNER, {**old, "model": "unavailable"})
            if bad_receipt or (scenario == "bad_blind" and phase == "blind"):
                await drive(runner)
                async with db() as session:
                    if bad_receipt:
                        [changed] = await inspect_attempts()
                        assert changed.family_check == "model_changed"
                        assert (
                            changed.reported_family is None
                            and changed.reported_model == "unapproved-model"
                        )
                    saved = await WorkbenchRepository(session).get_task(task)
                    assert (
                        saved["state"] == "FAILED"
                        and len(s.provider_requests) == initial + index + 1
                    )
                return
        await drive(runner)
        if scenario in ("budget", "no_route"):
            assert len(s.provider_requests) == initial + 3
            await adjudicate("review_adjudication", "accept_delivery")
        if scenario in ("two_reworks", "stop"):
            await drive(runner)
            assert len(s.provider_requests) == initial + 9
            await adjudicate(
                "review_adjudication",
                "stop" if scenario == "stop" else "accept_delivery",
            )
        delivery = (await client.get(path)).json()
        if scenario == "stop":
            assert delivery["execution_state"] == "CANCELLED"
            return
        if rework and scenario not in ("budget", "no_route"):
            from app.application.workbench.delegation_receipts import handoffs

            async with db() as session:
                repo = WorkbenchRepository(session)
                handback = (await handoffs(repo, OWNER, task))["parents"][0]
                assert handback["missing"] == []
                reviewer = next(
                    c
                    for c in handback["children"]
                    if c["rounds"][0]["request"]["role"] == ["second"]
                )
                finals = [r["receipts"][-1] for r in reviewer["rounds"]]
                assert all(
                    r["state"] == "COMPLETED" and Decimal(r["cost"]) > 0 for r in finals
                )
                models = [r["executor"]["reported_model"] for r in finals]
                assert models == (
                    ["review-model"] * 2 + ["review-replacement"] * 2
                    if scenario == "changed_route"
                    else ["review-model"] * 6
                )
                task_row = await repo.get_task(task)
                assert Decimal(task_row["budget"]["used"]) == sum(
                    Decimal(r["receipts"][-1]["cost"])
                    for c in handback["children"]
                    for r in c["rounds"]
                )

        if scenario in (
            "pass",
            "two_sources",
            "changed_route",
            "two_reworks",
            "reviewer_only",
        ):
            before = len(s.provider_requests)
            records = await inspect_attempts()
            assert len(records) == len(phases)
            for index, (phase, record) in enumerate(zip(phases, records, strict=True)):
                reviewer = phase in ("blind", "comparison", "join")
                separate = reviewer or phase == "independent"
                assert record.member == ("separate" if separate else "original")
                assert record.isolation_check == ("verified" if index else None)
                assert record.reported_family == ("review" if reviewer else "primary")
                assert record.family_check == ("different" if reviewer else None)
                if reviewer:
                    assert record.reported_model == (
                        "review-replacement"
                        if override or (scenario == "changed_route" and index > 2)
                        else "review-model"
                    )
            if scenario == "pass":
                await check_unverified(db, task)
            assert len(s.provider_requests) == before

        assert delivery["execution_state"] == "SUCCEEDED" and list(
            delivery["delivery"].values()
        ) == ["ready"]
        if scenario == "two_sources":
            from service_step_support import verify_step

            await verify_step(db, monkeypatch, task)
        if scenario in ("pass", "two_sources"):
            from expert_duty_support import verify_period

            await verify_period(
                db,
                monkeypatch,
                client,
                path,
                delivery,
                expert.reference,
                qualified,
                carry=scenario == "two_sources",
            )
        assert len(s.provider_requests) == initial + len(phases)


async def check_unverified(db, task):
    async with db() as session:
        repo = WorkbenchRepository(session)
        original, blind, comparison = await repo.list_task_events(
            task, types=("attempt/opened",)
        )
        sid = str(original["session_id"])
        producer = await repo.get_attempt(str(original["attempt_id"]))
        attempt = await repo.get_attempt(str(blind["attempt_id"]))
        compared = await repo.get_attempt(str(comparison["attempt_id"]))
        for field in (
            "worker",
            "thread",
            "gateway",
            "response",
            "policy",
            "member",
            "bad_id",
            "producer",
        ):
            tx = await session.begin_nested()
            try:
                refs = deepcopy(attempt["refs"])
                if field in ("worker", "thread"):
                    refs["instruction_thread"][field] = producer["refs"][
                        "instruction_thread"
                    ][field]
                elif field == "gateway":
                    refs["instruction_gateway"]["uid"] = producer["refs"][
                        "instruction_gateway"
                    ]["uid"]
                elif field == "bad_id":
                    refs["instruction_usage"]["response_id"] = ["not a receipt"]
                elif field == "producer":
                    old = deepcopy(producer["refs"])
                    old["agent_dispatch"]["participant_id"] = str(uuid4())
                    await repo.update_attempt(str(producer["id"]), refs=old)
                elif field == "response":
                    refs["instruction_usage"]["response_id"] = compared["refs"][
                        "instruction_usage"
                    ]["response_id"]
                elif field == "policy":
                    refs["instruction_quote"]["family"] = "different"
                else:
                    refs["review_member"] = "wrong"
                await repo.update_attempt(str(attempt["id"]), refs=refs)
                value = await execution_evidence(repo, sid, str(blind["id"]), OWNER)
                if field == "member":
                    assert value.path == "unknown" and value.reported_model is None
                elif field == "policy":
                    assert value.reported_family is None and value.family_check is None
                else:
                    assert value.family_check == "unverified"
                    assert value.isolation_check == (
                        "verified"
                        if field in ("response", "producer", "bad_id")
                        else "unverified"
                    )
            finally:
                await tx.rollback()
        # A fresh read after rollback must recover both checks.
        assert (
            await execution_evidence(repo, sid, str(comparison["id"]), OWNER)
        ).family_check == "different"
        assert (
            await execution_evidence(repo, sid, str(blind["id"]), OWNER)
        ).family_check == "different"
