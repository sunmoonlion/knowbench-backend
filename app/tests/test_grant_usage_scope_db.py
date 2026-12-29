"""Follow one shared decision either as a whole or from a single resource edition."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from program_control_fixture import withdraw
from sqlalchemy import text
from test_capabilities_db import OTHER, OWNER, approval, service
from test_formal_method_use_routes_db import application
from test_program_contracts import program_contract
from test_receipt_scenes_db import FIELD, ORDER, READ_POLICY, receipt_scopes
from test_resource_grants_db import query
from test_resource_history_db import populate, search
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal
from tool_invocation_support import read_skill, request_call

from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user


async def test_one_decision_does_not_broaden_resource_or_version_scope(db):
    scopes, task, _, skill, _, key, remote = await receipt_scopes(db)
    sid, token = scopes["expert"]

    def factory(repo):
        return service(repo, remote, operations=(READ_POLICY,))

    async with db() as session:
        svc = factory(WorkbenchRepository(session))
        await read_skill(svc, sid, token, {"skill_id": skill["id"], "path": "SKILL.md"})
        staged = await request_call(
            svc, sid, token, key, {"id": ORDER, FIELD: skill["id"]}
        )
        call = await svc.repo.capability_call(OWNER, staged["call_id"])
        result = await svc.actions.decide(OWNER, call["id"], approval(call))
        assert result["status"] == "succeeded"
    app = application(db, factory)
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as http:
        group = {"task_id": str(task), "view": "all", "basis": "decision"}
        [grant] = (await query(http, **group))["items"]
        assert len(grant["paths"]) == 2
        decision = grant["grant_id"]
        all_records = await search(http, decision_id=decision)
        assert all_records["matched"] == 2
        assert {r["status"] for r in all_records["items"]} == {"used", "succeeded"}
        for path in grant["paths"]:
            scope = {"asset_id": path["asset_id"], "version": path["version"]}
            [specific] = (await query(http, **group, **scope))["items"]
            assert specific["grant_id"] == decision and specific["paths"] == [path]
            [record] = (await search(http, decision_id=decision, **scope))["items"]
            assert (
                record["asset_id"] == path["asset_id"]
                and record["version"] == path["version"]
            )
            assert (record["resource"] == "skill") == (path["asset_id"] == skill["id"])
            assert not (
                await query(http, **group, asset_id=path["asset_id"], version="other")
            )["matched"]
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert not (await query(http, **group))["items"]
        assert not (await search(http, decision_id=decision))["total"]
    assert remote.calls == [(READ_POLICY.tool_name, {"id": ORDER})]


async def test_registration_date_is_independent_of_later_program_controls(db):
    source = uuid4()
    now = datetime.now(UTC)
    registered = now - timedelta(days=4)
    digest = "sha256:" + sha256(b"private-implementation").hexdigest()
    async with db.begin() as s:
        await s.execute(
            text("""
            INSERT INTO workbench_registry_sources
            (owner_actor_id,source_id,version,kind,name,content,digest,program_contract,registered_at)
            VALUES (:owner,:source,1,'script','Delivery','private-implementation',:digest,
                    CAST(:contract AS jsonb),:registered)
            """),
            dict(
                owner=OWNER,
                source=source,
                digest=digest,
                contract=program_contract().model_dump_json(),
                registered=registered,
            ),
        )
    async with db() as s:
        await withdraw(WorkbenchRepository(s), OWNER, str(source), 1, digest)
        later = await s.scalar(
            text(
                "SELECT withdrawn_at FROM workbench_registry_sources WHERE source_id=:id"
            ),
            {"id": source},
        )
        assert later and later > registered
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as http:
        scope = {
            "asset_id": str(source),
            "version": "1",
            "basis": "registration",
            "view": "all",
        }
        [grant] = (
            await query(
                http, **scope, since=registered.isoformat(), until=later.isoformat()
            )
        )["items"]
        assert datetime.fromisoformat(grant["decided_at"]) == registered
        assert datetime.fromisoformat(grant["paths"][0]["changed_at"]) == later
        # The filter covers the effective date and actual revisions independently.
        assert (await query(http, **scope, since=later.isoformat()))["items"] == [grant]
        assert not (
            await query(
                http,
                **scope,
                since=(registered + timedelta(days=1)).isoformat(),
                until=later.isoformat(),
            )
        )["items"]


async def test_complete_call_number_does_not_match_another_calls_purpose(db):
    _, task = await populate(db, count=3)
    async with db.begin() as s:
        lookup = await s.scalar(
            text(
                "select id from workbench_calls where status='unknown' and task_id=:task"
            ),
            {"task": task},
        )
        assert lookup
        await s.execute(
            text("""update workbench_calls set detail=jsonb_set(detail,'{purpose}',to_jsonb(cast(:phrase as text)))
            where task_id=:task and kind='tool' and status='succeeded'"""),
            {"task": task, "phrase": f"See receipt {lookup}"},
        )
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as http:
        for term in (str(lookup), str(lookup).upper()):
            page = await search(http, term=term)
            assert page["matched"] == 1 and page["items"][0]["record_id"] == str(lookup)
        assert (await search(http, term="See receipt"))["matched"] == 1
        assert (await search(http, term=str(task).upper()))["matched"] == 3
