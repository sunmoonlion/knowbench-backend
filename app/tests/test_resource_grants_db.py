"""Cross-resource grants are counted by original decision, never inferred from use."""

from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from test_formal_method_use_routes_db import application
from test_resource_decisions_db import command
from test_resource_delegation_runtime_db import prepare, request_call, setup
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.application.workbench.resource_history import detail, history
from app.application.workbench.resource_permissions import (
    decide_resource,
    resource_page,
)
from app.domain.workbench.resource_history import UsageFilters
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware.auth import get_web_current_user

PATH = "/api/workbench/method-skill-center/grants/search"


async def query(http, **data):
    response = await http.post(PATH, json=data)
    assert response.status_code == 200, response.text[:300]
    assert "no-store" in response.headers["cache-control"]
    for field in [
        "arguments",
        "response",
        "secret",
        "token",
        "content",
        "policy_digest",
        "tool_key",
    ]:
        assert f'"{field}"' not in response.text
    return response.json()


async def test_one_authority_two_paths_and_reconfirmation_have_independent_receipts(db):
    ctx = await setup(db, include_report=True)
    app = application(db, ctx.service)
    async with (
        db() as s,
        AsyncClient(transport=ASGITransport(app), base_url="http://testserver") as http,
    ):
        repo = WorkbenchRepository(s)
        svc = ctx.service(repo)

        async def decide(action, *indices):
            [g] = (await resource_page(svc, OWNER, ctx.tid)).requests
            return await decide_resource(
                svc, OWNER, ctx.tid, command(g, action, *(g.paths[i] for i in indices))
            )

        receipt = await decide("grant", 0, 1)
        first = await query(http, limit=1)
        assert first["matched"] == 2 and first["cursor"]
        [both] = first["items"]
        assert both["grant_id"] == str(receipt.operation_id)
        assert [p["state"] for p in both["paths"]] == ["active", "active"]
        assert all(p["purpose"] and p["entry"] for p in both["paths"])
        [resource] = (await query(http, limit=1, cursor=first["cursor"]))["items"]
        assert resource["basis"] == "installation"
        assert (await query(http, asset_id=resource["grant_id"]))["matched"] == 2
        assert not (await query(http, asset_id=resource["grant_id"], version="other"))[
            "items"
        ]
        assert not (
            await history(
                repo,
                OWNER,
                UsageFilters.model_validate({"decision_id": receipt.operation_id}),
            )
        ).matched
        assert not ctx.remote.calls
        await decide("withdraw", 1)
        stale = await http.post(PATH, json={"limit": 1, "cursor": first["cursor"]})
        assert stale.status_code == 409
        now = await query(http, task_id=ctx.tid)
        assert len(now["gaps"]) == 1
        assert [p["state"] for p in now["items"][0]["paths"]] == ["active", "withdrawn"]
        kept, removed = now["items"][0]["paths"]
        active = await query(http, task_id=ctx.tid, term=kept["step"])
        assert active["items"][0]["paths"] == [kept]
        assert not active["gaps"]
        inactive = await query(
            http, task_id=ctx.tid, term=removed["step"], view="inactive"
        )
        assert inactive["items"][0]["paths"] == [removed]
        assert len(inactive["gaps"]) == 1 and "context" not in inactive["gaps"][0]
        assert not (await query(http, task_id=ctx.tid, term=removed["step"]))["matched"]
        second = await decide("grant", 1)
        assert second.operation_id != receipt.operation_id
        current = await query(http, task_id=ctx.tid)
        assert current["matched"] == 2 and not current["gaps"]
        assert (await query(http, view="inactive", basis="decision"))["matched"] == 1
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert not (await query(http, view="all", grant_id=both["grant_id"]))["items"]
        assert (
            await http.post(PATH, json={"limit": 1, "cursor": first["cursor"]})
        ).status_code == 409
        assert not ctx.remote.calls

    _, token = await prepare(db, ctx)
    async with db() as s:
        repo = WorkbenchRepository(s)
        staged = await request_call(
            ctx.service(repo), ctx.sid, token, ctx.key, {"to": "test@example.test"}
        )
        evidence = await detail(repo, OWNER, staged["call_id"])
        assert evidence.decision_id == receipt.operation_id
        assert evidence.authorization_revision == receipt.revision
        assert evidence.approval and evidence.approval.destination
        assert "test@example.test" in evidence.approval.resources[0].values
        assert (
            await history(
                repo,
                OWNER,
                UsageFilters.model_validate({"decision_id": receipt.operation_id}),
            )
        ).matched == 1
        assert not (
            await history(
                repo,
                OWNER,
                UsageFilters.model_validate({"decision_id": second.operation_id}),
            )
        ).matched
        assert not ctx.remote.calls


async def test_current_read_and_qualification_are_distinct_and_rechecked(db):
    import test_connector_approval_scopes_db as scopes
    from test_capabilities_db import approval, service

    from app.application.workbench.read_approvals import withdraw_read
    from app.domain.workbench.read_approvals import ReadWithdrawal

    remote = scopes.Records()
    sid, _, key, token = await scopes.setup(db, remote, scopes.READ)

    def build(repo):
        return service(repo, remote, operations=(scopes.READ_POLICY,))

    async with (
        db() as s,
        AsyncClient(
            transport=ASGITransport(application(db, build)),
            base_url="http://testserver",
        ) as http,
    ):
        svc = build(WorkbenchRepository(s))
        a, b = [
            await scopes.prompt(
                svc, sid, token, key, {"id": "report", "view": "summary"}, n
            )
            for n in ("a", "b")
        ]
        for call in (a, b):
            await svc.actions.decide(
                OWNER,
                call["id"],
                approval(call).model_copy(update={"remember_read": True}),
            )
        rows = await query(http, basis="read")
        assert rows["matched"] == 2, rows
        first = rows["items"][0]
        await withdraw_read(
            svc,
            OWNER,
            first["grant_id"],
            ReadWithdrawal(operation_id=uuid4(), revision=first["revision"]),
        )
        assert (await query(http, basis="read"))["matched"] == 1
        assert (await query(http, basis="installation"))["matched"] == 1
        inactive = (await query(http, view="inactive"))["items"]
        assert {g["basis"] for g in inactive} == {"installation", "read"}
        [old] = (await query(http, view="inactive", basis="read"))["items"]
        assert (
            old["grant_id"] == first["grant_id"]
            and old["paths"][0]["state"] == "withdrawn"
        )
        fact = await detail(svc.repo, OWNER, first["grant_id"])
        assert fact.read_withdrawn and fact.approval and fact.approval.revoked
        assert len(remote.calls) == 2


async def test_program_versions_page_without_contents_and_invalidate_on_withdrawal(db):
    from hashlib import sha256

    from program_control_fixture import withdraw
    from sqlalchemy import text
    from test_capabilities_db import service
    from test_program_contracts import program_contract

    key = str(uuid4())
    digest = "sha256:" + sha256(b"private-implementation").hexdigest()
    async with db.begin() as s:
        await s.execute(
            text("""
            INSERT INTO workbench_registry_sources
            (owner_actor_id,source_id,version,kind,name,content,digest,program_contract)
            SELECT :owner,:key,i,'script','local-'||i,'private-implementation',:digest,
                   CASE WHEN i > 1 THEN CAST(:contract AS jsonb) END
            FROM generate_series(1,106) i
            """),
            {
                "owner": OWNER,
                "key": key,
                "digest": digest,
                "contract": program_contract().model_dump_json(),
            },
        )
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as http:
        ids = set()
        assert (await query(http, asset_id=key, version="1"))["matched"] == 0
        [old] = (await query(http, asset_id=key, version="1", view="inactive"))["items"]
        assert old["paths"][0]["state"] == "unavailable"
        page = await query(http, limit=31)
        first = page["cursor"]
        while True:
            assert page["matched"] == 105 and "private-implementation" not in str(page)
            for row in page["items"]:
                assert row["reference"] == key and row["grant_id"] not in ids
                assert row["paths"][0]["entry"] == "run.py"
                ids.add(row["grant_id"])
            if not page["cursor"]:
                break
            page = await query(http, limit=31, cursor=page["cursor"])
        assert len(ids) == 105
        async with db() as s:
            await withdraw(WorkbenchRepository(s), OWNER, key, 2, digest)
        assert (
            await http.post(PATH, json={"limit": 31, "cursor": first})
        ).status_code == 409
        assert (await query(http, asset_id=key, version="2"))["matched"] == 0
        [original] = (await query(http, asset_id=key, version="2", view="inactive"))[
            "items"
        ]
        assert original["grant_id"] in ids
        assert (await query(http, asset_id=key, version="3"))["matched"] == 1


async def test_operator_evidence_is_bound_to_exact_subject_and_entry_without_calling(
    db,
):
    from test_capabilities_db import OPERATION, URL, Remote, body, service
    from test_source_licenses import license_record

    from app.domain.workbench.source_licenses import SourceLicenseCatalog

    remote = Remote()
    source = {
        "kind": "mcp",
        "source": URL,
        "version": OPERATION.version,
        "entry": "send",
        "digest": "sha256:" + OPERATION.descriptor_digest,
    }
    issued = license_record(source, subject=principal(OWNER).subject)
    other = license_record(source, record_id="foreign-proof", subject="elsewhere")

    def build(repo):
        svc = service(repo, remote)
        svc.formal_sources.source_licenses = SourceLicenseCatalog((issued, other))
        return svc

    async with db() as s:
        svc = build(WorkbenchRepository(s))
        first = await svc.library.create_connection(OWNER, body())
        second = await svc.library.create_connection(
            OWNER,
            body("other-account").model_copy(
                update={"account_label": "second@example.test"}
            ),
        )
    async with AsyncClient(
        transport=ASGITransport(application(db, build)), base_url="http://testserver"
    ) as http:
        rows = await query(http, basis="platform")
        [grant] = rows["items"]
        assert {p["asset_id"] for p in grant["paths"]} == {first["id"], second["id"]}
        assert grant["reference"] == issued.record_id
        assert all(
            x not in str(rows)
            for x in ("foreign-proof", "only-server-knows", issued.evidence.reference)
        )
        assert (await query(http, basis="installation", term="second@example.test"))[
            "matched"
        ] == 1
        assert not (await query(http, basis="decision"))["items"]
        assert not remote.calls
