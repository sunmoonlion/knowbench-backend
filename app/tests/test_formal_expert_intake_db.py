import asyncio
import json
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_find_expert_db import _project
from test_formal_orchestration_admission import shape
from test_knowbot_test_runs_db import runner_for, setup_test_computer
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db
from test_workbench_task_runtime_db import ScriptedAppServer, close, drive

from app.application.workbench.find_expert import FindExpertService
from app.application.workbench.formal_expert_intake import confirm
from app.application.workbench.registry_catalog import SceneRegistry
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion
from app.domain.workbench.formal_expert_match import assess_proposal, verify_options
from app.domain.workbench.formal_method_generated import MethodRef
from app.infrastructure.workbench.repository import WorkbenchRepository


class Registry:
    def __init__(self, owner=OWNER):
        self.owner = owner
        self.entries = {}
        self.definitions = {}
        root, _, _, deps = shape()
        self.dependencies = {d.reference: d.draft.definition for d in deps.values()}
        for label in ("逐笔", "汇总"):
            data = root.draft.definition.document()
            data["capability_declaration"].update(
                title=label,
                purpose="核对交易",
                applies_when=["交易明细"],
                excludes=["现金盘点"],
                promises={"result": label + "差异表"},
            )
            data["how_to_validate"][0]["promise_id"] = "result"
            definition = type(root.draft.definition).model_validate(data)
            ref = MethodRef(method_id=uuid4(), version=2, digest=definition.digest())
            self.definitions[ref] = definition
            self.entries[ref] = self.public_declaration(ref, definition)

    public_declaration = staticmethod(SceneRegistry.public_declaration)

    async def closure_definitions(self, owner, root, references, *, temporary):
        assert root in self.entries and not temporary
        return await self.planning_definitions(owner, references)

    async def planning_definitions(self, owner, references):
        assert owner == self.owner
        return {r: self.dependencies[r] for r in references if r in self.dependencies}

    async def planning_definition(self, owner, reference, *, experts_only):
        await self.planning_declaration(owner, reference, experts_only=experts_only)
        return self.definitions[reference]

    async def planning_versions(self, owner, limit, offset, *, query):
        assert owner == self.owner and query.stage == "expert"
        return {"items": [v["reference"] for v in self.entries.values()], "next": None}

    def reference(self, row):
        return row

    async def planning_declaration(self, owner, reference, *, experts_only):
        assert owner == self.owner and experts_only
        if reference not in self.entries:
            raise NotFound("access revoked")
        return self.entries[reference]


def proposal(registry):
    return {
        "contract": "knowbench/expert-match/v5",
        "requirements": [
            {
                "id": "r",
                "kind": "result",
                "statement": "交付差异表",
                "question_quote": "差异表",
                "required": True,
            }
        ],
        "outcome": "candidates",
        "picks": [
            {
                "reference": v["reference"],
                "reason": v["declaration"]["title"],
                "coverage": [
                    {"requirement": "r", "promise": "result", "quote": "差异表"}
                ],
                "limitations": [],
            }
            for v in registry.entries.values()
        ],
        "explanation": "交付粒度不同",
        "clarification": None,
    }


def web_app(db, registry, monkeypatch):
    from test_formal_method_use_routes_db import application

    from app.interfaces.http.web import workbench_expert as routes

    app = application(db, lambda repo: None)

    async def session():
        async with db() as s:
            yield s

    async def wake():
        pass

    async def no_library_access():
        raise AssertionError("no material was selected")

    app.dependency_overrides[routes.get_web_knowbase_token_provider] = lambda: (
        no_library_access
    )
    app.dependency_overrides[routes.get_db_session] = session
    monkeypatch.setattr(
        routes,
        "find_expert_service",
        lambda s: FindExpertService(
            WorkbenchRepository(s), unified_entry_enabled=True, formal_registry=registry
        ),
    )
    monkeypatch.setattr(routes, "publish_commands_wakeup", wake)
    return app


async def test_project_match_compares_pins_and_confirms_once(db, monkeypatch):
    registry = Registry()
    result = proposal(registry)
    bad = deepcopy(result)
    bad["picks"][0]["coverage"][0]["quote"] = "捏造承诺"
    fake = ScriptedAppServer([json.dumps(bad), json.dumps(result)])
    await fake.start()
    runner = runner_for(db)
    try:
        await setup_test_computer(db, fake)
        project = await _project(db)

        async def start():
            async with db() as session:
                finder = FindExpertService(
                    WorkbenchRepository(session),
                    unified_entry_enabled=True,
                    formal_registry=registry,
                )
                return await finder.start(
                    owner_actor_id=OWNER,
                    project_id=project,
                    question="需要差异表",
                    idempotency_key="formal-project-round",
                    budget_limit=Decimal("2"),
                    match_contract="knowbench/expert-match/v5",
                )

        made, retry = await asyncio.gather(start(), start())
        assert made == retry
        await drive(runner)
        assert len(fake.turn_inputs) == 2
        assert (
            "逐笔差异表" in fake.turn_inputs[0]
            and "捏造承诺" not in fake.turn_inputs[0]
        )
        tid = made["task_id"]
        async with db() as session:
            finder = FindExpertService(
                WorkbenchRepository(session),
                unified_entry_enabled=True,
                formal_registry=registry,
            )
            outcome = await finder.result(OWNER, tid)
            assert outcome["state"] == "SUCCEEDED", outcome
            review = outcome["formal"]
            assert len(review["options"]) == 2 and review["selected"] is None
        pins = list(registry.entries)

        async def select(pin, fingerprint=review["review_digest"]):
            async with db() as session:
                return await confirm(
                    WorkbenchRepository(session),
                    registry,
                    OWNER,
                    tid,
                    SimpleNamespace(reference=pin, review_digest=fingerprint),
                )

        with pytest.raises(StaleStateVersion):
            await select(pins[0], "sha256:" + "0" * 64)
        selected, replay = await asyncio.gather(select(pins[0]), select(pins[0]))
        assert selected == replay
        async with db() as session:
            finder = FindExpertService(
                WorkbenchRepository(session),
                unified_entry_enabled=True,
                formal_registry=registry,
            )
            counts = text(
                "SELECT (SELECT count(*) FROM workbench_tasks), "
                "(SELECT count(*) FROM workbench_calls), "
                "(SELECT count(*) FROM workbench_artifacts)"
            )
            before = (await session.execute(counts)).one()
            other = registry.entries.pop(pins[1])
            result = (await finder.result(OWNER, tid))["formal"]
            assert (
                result["selected"] == selected["reference"]
                and len(result["options"]) == 1
            )
            preview = result["scope_preview"]
            assert [s["id"] for s in preview["steps"]] == ["only"]
            assert preview["inputs"][0]["required_by"] == ["only"]
            assert preview["requirements"][0]["resource_roles"] == ["recipient"]
            assert preview["outputs"][0]["step"] == "only"
            assert "test@example.test" not in json.dumps(preview)
            assert (
                preview == (await finder.result(OWNER, tid))["formal"]["scope_preview"]
            )
            assert len(fake.turn_inputs) == 2
            assert (await session.execute(counts)).one() == before
            registry.entries[pins[1]] = other
        app = web_app(db, registry, monkeypatch)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            page = await client.get(f"/api/workbench/find-expert/{tid}")
            assert (
                page.status_code == 200 and "no-store" in page.headers["cache-control"]
            )
            assert page.json()["formal"]["scope_preview"]["steps"][0]["id"] == "only"
            refused = await client.put(
                f"/api/workbench/find-expert/{tid}/end",
                json={"review_digest": review["review_digest"]},
            )
            assert refused.status_code == 409
            assert len(fake.turn_inputs) == 2
        with pytest.raises(IdempotencyConflict):
            await select(pins[1])
        async with db() as session:
            repo = WorkbenchRepository(session)
            assert (
                len(
                    await repo.list_task_events(
                        tid, types=("task/formal_expert_selected",)
                    )
                )
                == 1
            )
            with pytest.raises(NotFound):
                await FindExpertService(
                    repo, unified_entry_enabled=True, formal_registry=registry
                ).result(str(uuid4()), tid)
        removed = registry.entries.pop(pins[0])
        async with db() as session:
            with pytest.raises(NotFound):
                await FindExpertService(
                    WorkbenchRepository(session),
                    unified_entry_enabled=True,
                    formal_registry=registry,
                ).result(OWNER, tid)
        with pytest.raises(NotFound):
            await select(pins[0])
        assert await start() == made
        registry.entries[pins[0]] = removed
        async with db() as session:
            finder = FindExpertService(
                WorkbenchRepository(session),
                unified_entry_enabled=True,
                formal_registry=registry,
            )
            revision = await finder.start(
                owner_actor_id=OWNER,
                project_id=project,
                question="仅核对逐笔差异表",
                reference=pins[0],
                revises=tid,
                idempotency_key="formal-revision-2",
                budget_limit=Decimal("2"),
                match_contract="knowbench/expert-match/v5",
            )
            assert (await finder.result(OWNER, tid))["superseded_by"] == revision[
                "task_id"
            ]
            new_snapshot = await finder.repo.list_task_events(
                revision["task_id"], types=("task/formal_expert_directory",)
            )
            assert [
                entry["reference"] for entry in new_snapshot[0]["payload"]["items"]
            ] == [removed["reference"]]
            with pytest.raises(StaleStateVersion, match="newer revision"):
                await finder.start(
                    owner_actor_id=OWNER,
                    project_id=project,
                    question="另一版本",
                    revises=tid,
                    idempotency_key="concurrent-revision",
                    budget_limit=Decimal("2"),
                    match_contract="knowbench/expert-match/v5",
                )
        with pytest.raises(StaleStateVersion, match="revised"):
            await select(pins[0])

    finally:
        await close(runner)
        await fake.close()


def test_match_with_a_blocking_question_offers_no_candidate():
    registry = Registry()
    result = {**proposal(registry), "clarification": "请确认比较期间？"}
    directory = {"items": list(registry.entries.values())}
    match = assess_proposal("差异表", directory, result)
    assert match.outcome == "clarify" and not match.picks
    assert match.clarification == result["clarification"]
    assert verify_options("差异表", directory, match.model_dump(mode="json")) == match
    with pytest.raises(ValueError, match="Candidate missing"):
        assess_proposal("差异表", {"items": []}, result)


def test_every_mandatory_delivery_needs_a_real_promise_and_output():
    registry = Registry()
    result = proposal(registry)
    result["requirements"].append(
        {**result["requirements"][0], "kind": "constraint", "id": "req_input_shape"}
    )
    with pytest.raises(
        ValueError,
        match="Missing coverage for required delivery or constraint IDs: req_input_shape",
    ):
        verify_options("差异表", {"items": list(registry.entries.values())}, result)


async def test_web_intake_empty_directory_starts_no_model_and_named_match_reopens(
    db, monkeypatch
):
    registry = Registry()
    entries = registry.entries.copy()
    registry.entries.clear()
    fake = ScriptedAppServer([])
    await fake.start()
    try:
        await setup_test_computer(db, fake)
        project = await _project(db)
        app = web_app(db, registry, monkeypatch)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            url = f"/api/workbench/projects/{project}/find-expert"
            body = {
                "question": "差异表",
                "idempotency_key": "formal-route-1",
                "match_budget": {"limit": "2", "currency": "CNY"},
                "match_contract": "knowbench/expert-match/v5",
            }
            old = {k: v for k, v in body.items() if k != "match_budget"}
            assert (await client.post(url, json=old)).status_code == 422
            legacy = {**old, "budget_limit": "2"}
            assert (await client.post(url, json=legacy)).status_code == 422
            for limit in ("0", "-1", "101", "0.0000001"):
                bad = {**body, "match_budget": {"limit": limit, "currency": "CNY"}}
                assert (await client.post(url, json=bad)).status_code == 422
            empty = await client.post(url, json=body)
            assert empty.status_code == 201 and empty.json()["empty"] is True
            assert empty.json()["next"] is None
            async with db() as s:
                assert await s.scalar(text("SELECT count(*) FROM workbench_tasks")) == 0
            # One window contains only tools. The next window contains experts.
            # Each request scans just the requested window and rechecks current access.
            calls = []

            async def windows(owner, limit, offset, *, query):
                assert owner == OWNER and limit == 8 and query.stage == "expert"
                calls.append(offset)
                if offset == 0:
                    return {"items": [], "next": 96}
                assert offset == 96
                return {
                    "items": [v["reference"] for v in registry.entries.values()],
                    "next": None,
                }

            monkeypatch.setattr(registry, "planning_versions", windows)
            first = await client.post(url, json=body)
            assert first.json()["empty"] is True and first.json()["next"] == 96
            continuation = {**body, "directory_offset": first.json()["next"]}
            exhausted = await client.post(url, json=continuation)
            assert (
                exhausted.json()["empty"] is True and exhausted.json()["next"] is None
            )
            async with db() as s:
                assert await s.scalar(text("SELECT count(*) FROM workbench_tasks")) == 0
            registry.entries.update(entries)
            found = await client.post(url, json=continuation)
            assert found.status_code == 201 and found.json()["task_id"]
            assert (await client.post(url, json=continuation)).json() == found.json()
            assert (await client.post(url, json=body)).status_code == 409
            assert calls == [0, 96, 96]
            named = next(iter(entries))
            assert (
                await client.post(
                    url,
                    json={**continuation, "reference": named.model_dump(mode="json")},
                )
            ).status_code == 409
            registry.entries.clear()
            body["idempotency_key"] = "formal-named-1"
            body["reference"] = named.model_dump(mode="json")
            assert (await client.post(url, json=body)).status_code == 404
            registry.entries.update(entries)
            made = await client.post(url, json=body)
            assert made.status_code == 201, made.text
            tid = made.json()["task_id"]
            assert (await client.post(url, json=body)).json() == made.json()
            recovered = await client.get(f"/api/workbench/find-expert/{tid}")
            assert (
                recovered.status_code == 200
                and recovered.json()["question"] == body["question"]
            )
            assert "no-store" in recovered.headers["cache-control"]
            pending = await client.put(
                f"/api/workbench/find-expert/{tid}/selection",
                json={"reference": body["reference"], "review_digest": named.digest},
            )
            assert pending.status_code == 409
    finally:
        await fake.close()


async def test_end_verified_no_match_is_durable_and_fences_revisions(db, monkeypatch):
    registry = Registry()
    answer = {
        **proposal(registry),
        "outcome": "no_match",
        "picks": [],
        "explanation": "缺少逐行凭证",
    }
    fake = ScriptedAppServer([json.dumps(answer)])
    await fake.start()
    runner = runner_for(db)
    try:
        await setup_test_computer(db, fake)
        project = await _project(db)
        base = f"/api/workbench/projects/{project}/find-expert"
        start = {
            "question": "需要差异表",
            "idempotency_key": "no-match-history",
            "match_budget": {"limit": "2", "currency": "CNY"},
            "match_contract": "knowbench/expert-match/v5",
        }
        async with AsyncClient(
            transport=ASGITransport(app=web_app(db, registry, monkeypatch)),
            base_url="http://testserver",
        ) as client:
            opened = await client.post(base, json=start)
            tid = opened.json()["task_id"]
            path = f"/api/workbench/find-expert/{tid}"
            invalid = {"review_digest": "sha256:" + "0" * 64}
            assert (await client.put(path + "/end", json=invalid)).status_code == 409
            await drive(runner)
            original = (await client.get(path)).json()["formal"]
            assert original["match"]["outcome"] == "no_match" and not original["ended"]
            assert (await client.put(path + "/end", json=invalid)).status_code == 409
            receipt = {"review_digest": original["review_digest"]}
            from app.application.workbench.formal_expert_intake import end_unmatched

            async with db() as session:
                with pytest.raises(NotFound):
                    await end_unmatched(
                        WorkbenchRepository(session),
                        str(uuid4()),
                        tid,
                        receipt["review_digest"],
                    )
            results = await asyncio.gather(
                *(client.put(path + "/end", json=receipt) for _ in range(2))
            )
            assert all(r.status_code == 200 and r.json() == receipt for r in results)
            assert (await client.get(path)).json()["formal"] == {
                **original,
                "ended": True,
            }
            assert (await client.post(base, json=start)).json()["task_id"] == tid
            registry.entries.clear()
            refused = await client.post(
                base,
                json={**start, "revises": tid, "idempotency_key": "stale-revision"},
            )
            assert refused.status_code == 409, refused.text
            async with db() as session:
                repo = WorkbenchRepository(session)
                assert (
                    len(
                        await repo.list_task_events(
                            tid, types=("task/formal_expert_ended",)
                        )
                    )
                    == 1
                )
                assert (
                    await session.scalar(text("SELECT count(*) FROM workbench_tasks"))
                    == 1
                )
            assert len(fake.turn_inputs) == 1
    finally:
        await close(runner)
        await fake.close()


def test_frozen_scope_exposes_the_declared_output_presence():
    from app.domain.workbench.formal_expert_match import frozen_scope

    root, *_ = shape()
    baseline = root.draft.definition
    doc = baseline.document()
    graph = doc["procedure"]
    name, export = next(iter(graph["exports"].items()))
    assert export["always_present"]
    step = next(step for step in graph["steps"] if step["id"] == export["step"])
    assert step["always_required"]
    export["always_present"] = False
    step["outputs"][export["output"]]["required"] = False
    optional = type(baseline).model_validate(doc)
    assert baseline.interfaces()["outputs"][name]["always_present"]
    assert not optional.interfaces()["outputs"][name]["always_present"]
    assert frozen_scope(baseline)["outputs"][0]["always_present"] is True
    assert frozen_scope(optional)["outputs"][0]["always_present"] is False


@pytest.mark.asyncio
async def test_oversize_candidate_leaves_room_for_other_methods():
    from app.application.workbench.formal_expert_intake import directory_for

    registry = Registry()
    original, later = list(registry.definitions)
    definition = registry.definitions.pop(original)
    doc = definition.document()
    doc["capability_declaration"].update(
        purpose="逐项核对有来源的明细并列出差异。" * 1100,
        applies_when=["用户提供原始明细。" * 900],
    )
    definition = type(definition).model_validate(doc)
    large = original.model_copy(update={"digest": definition.digest()})
    registry.definitions[large] = definition
    registry.entries = {
        large: registry.public_declaration(large, definition),
        later: registry.entries[later],
    }
    page = await directory_for(registry, OWNER, "需要差异表", None)
    assert [entry["reference"] for entry in page["items"]] == [
        later.model_dump(mode="json")
    ]


@pytest.mark.asyncio
async def test_remaining_candidate_can_be_selected_after_withdrawal(db, monkeypatch):
    registry = Registry()
    available, withdrawn = registry.entries
    model = ScriptedAppServer([json.dumps(proposal(registry))])
    await model.start()
    runner = runner_for(db)
    try:
        await setup_test_computer(db, model)
        project = await _project(db)
        async with AsyncClient(
            transport=ASGITransport(app=web_app(db, registry, monkeypatch)),
            base_url="http://testserver",
        ) as client:
            made = await client.post(
                f"/api/workbench/projects/{project}/find-expert",
                json={
                    "question": "需要差异表",
                    "idempotency_key": "withdraw-one-match",
                    "match_budget": {"limit": "2", "currency": "CNY"},
                    "match_contract": "knowbench/expert-match/v5",
                },
            )
            assert made.status_code == 201
            path = "/api/workbench/find-expert/" + made.json()["task_id"]
            await drive(runner)
            before = await client.get(path)
            assert before.status_code == 200
            review = before.json()["formal"]
            assert len(review["options"]) == 2
            del registry.entries[withdrawn]
            after = await client.get(path)
            assert after.status_code == 200
            assert any(
                row.get("unavailable") for row in after.json()["formal"]["options"]
            )
            selected = await client.put(
                path + "/selection",
                json={
                    "reference": available.model_dump(mode="json"),
                    "review_digest": review["review_digest"],
                },
            )
            assert selected.status_code == 200
            assert (await client.get(path)).status_code == 200
            assert len(model.turn_inputs) == 1
    finally:
        await close(runner)
        await model.close()


async def test_populated_partial_directory_exposes_the_next_page():
    from app.application.workbench.formal_expert_intake import directory_for

    registry = Registry()
    original = registry.planning_versions

    async def paged(*args, **kwargs):
        page = await original(*args, **kwargs)
        return {**page, "next": 8}

    registry.planning_versions = paged
    page = await directory_for(registry, OWNER, "需要差异表", None)
    assert page["items"] and page["next"] == 8
