"""A maintenance receipt can locate an original item, never authorize its use."""

import asyncio
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_capabilities_db import Remote, body
from test_capability_routes_db import application, principal
from test_connection_oauth_db import Provider
from test_resource_delegation_runtime_db import setup
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench import resource_handoffs as flow
from app.application.workbench.resource_permissions import resource_page
from app.domain.workbench.resource_handoffs import HandoffRequest
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes
from app.interfaces.http.middleware.auth import get_web_current_user

ROOT = "/api/workbench/method-skill-center/handoffs"
CAP = "/api/workbench/capabilities"


def url(sid):
    return f"/api/workbench/sessions/{sid}/capabilities"


async def original(db, http):
    _, _, sid = await seed(db, kind="chat")
    initial = (await http.get(url(sid))).json()
    return dict(
        kind="mcp",
        operation_id=str(uuid4()),
        session_id=str(sid),
        selection_revision=initial["revision"],
    )


async def test_concurrent_return_and_no_change_to_selection(db):
    remote = Remote()
    app = application(db, remote)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        data = await original(db, http)
        assert (
            await http.post(ROOT, json={**data, "return_to": "/anything"})
        ).status_code == 422
        assert (
            await http.post(ROOT, json={**data, "selection_revision": 79})
        ).status_code == 409
        first, again = await asyncio.gather(
            *[http.post(ROOT, json=data) for _ in range(2)]
        )
        assert first.status_code == 200, first.text
        assert first.json() == again.json()
        item = first.json()
        assert (
            item["location"]["session_id"] == data["session_id"]
            and item["status"] == "open"
        )
        assert (
            await http.post(ROOT, json={**data, "kind": "skill"})
        ).status_code == 409
        ref = item["reference"]
        receipt = ROOT + "/" + ref
        create = "/api/workbench/method-skill-center/connections?handoff=" + ref
        app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
        assert (await http.get(receipt)).status_code == 404
        assert (
            await http.post(create, json=body().model_dump(mode="json"))
        ).status_code == 404
        app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
        results = await asyncio.gather(
            *[
                http.post(create, json=body(str(uuid4())).model_dump(mode="json"))
                for _ in range(2)
            ]
        )
        assert sorted(r.status_code for r in results) == [201, 409], [
            r.text for r in results
        ]
        asset = next(r.json() for r in results if r.status_code == 201)
        saved = await http.get(receipt)
        assert "no-store" in saved.headers["cache-control"]
        complete = saved.json()
        assert (
            complete["asset_id"] == asset["id"]
            and complete["asset_revision"] == asset["revision"]
        )
        assert complete["status"] == "completed" and complete["result_revision"] == 1
        assert (await http.post(receipt + "/cancel")).json() == complete
        assert (await http.post(ROOT, json=data)).json() == complete
        assert (await http.get(url(data["session_id"]))).json()["revision"] == data[
            "selection_revision"
        ]
        assert not remote.calls
        second = (
            await http.post(ROOT, json={**data, "operation_id": str(uuid4())})
        ).json()
        save = ROOT + "/" + second["reference"] + "/choice"
        pin = {"asset_id": asset["id"], "revision": asset["revision"]}
        assert (
            await http.post(save, json={**pin, "revision": pin["revision"] + 1})
        ).status_code == 409
        for _ in range(2):
            checked = (await http.post(save, json=pin)).json()
            assert (
                checked["result_revision"] == 1 and checked["asset_id"] == asset["id"]
            )
        assert (await http.get(url(data["session_id"]))).json()["revision"] == data[
            "selection_revision"
        ]
        async with db() as s:
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_capability_assets"))
                == 1
            )
            await s.execute(text("UPDATE workbench_sessions SET archived_at=now()"))
            await s.commit()
        gone = (await http.get(receipt)).json()
        assert gone["location"] is None and gone["source"] == "unavailable"
        assert gone["asset_id"] == asset["id"]


async def test_invalidated_origin_blocks_new_install_but_keeps_receipt(db):
    app = application(db, Remote())
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        data = await original(db, http)
        for reason in ("cancelled", "expired", "changed"):
            ref = (
                await http.post(ROOT, json={**data, "operation_id": str(uuid4())})
            ).json()["reference"]
            path = ROOT + "/" + ref
            if reason == "cancelled":
                for _ in range(2):
                    receipt = (await http.post(path + "/cancel")).json()
                    assert (
                        receipt["status"] == reason and receipt["result_revision"] == 1
                    )
            else:
                async with db() as s:
                    await s.execute(
                        text(
                            "UPDATE workbench_resource_handoffs SET expires_at=now()"
                            if reason == "expired"
                            else "UPDATE workbench_capability_selections SET revision=revision+1"
                        )
                    )
                    await s.commit()
                assert (await http.get(path)).json()["source"] == reason
            assert (
                await http.post(
                    "/api/workbench/method-skill-center/connections?handoff=" + ref,
                    json=body().model_dump(mode="json"),
                )
            ).status_code == 409
        async with db() as s:
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_capability_assets"))
                == 0
            )


async def test_exact_work_request(db):
    ctx = await setup(db, include_report=True)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = ctx.service(repo)
        [group] = (await resource_page(svc, OWNER, ctx.tid)).requests
        req = HandoffRequest.model_validate(
            dict(
                operation_id=str(uuid4()),
                task_id=ctx.tid,
                kind="mcp",
                request_id=group.request_id,
                request_revision=group.revision,
            )
        )
        receipt = await flow.issue(svc, OWNER, req)
        assert receipt.location and receipt.location.request_id == group.request_id
        assert (await flow.resolve(svc, OWNER, receipt.reference)) == receipt
        assert not await repo.resource_decisions(OWNER, ctx.tid)


async def test_oauth_late_return_replays_only_result(db, monkeypatch):
    provider = Provider(db, monkeypatch)
    app = application(db, provider.remote)

    async def svc():
        async with db() as session:
            yield provider.service(session)

    app.dependency_overrides[capability_routes.service] = svc
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://testserver"
    ) as http:
        data = await original(db, http)
        ref = (await http.post(ROOT, json=data)).json()["reference"]
        request = {
            **provider.request(),
            "name": "account",
            "locale": "en",
            "handoff_id": ref,
        }
        start = "/api/workbench/method-skill-center/authorizations"
        assert (
            await http.post(start, json={**request, "return_to": "/en/workbench/chat"})
        ).status_code == 422
        state = provider.grant((await http.post(start, json=request)).json())
        assert (await http.post(start, json=request)).status_code == 409
        assert (await http.post(ROOT + "/" + ref + "/cancel")).json()[
            "status"
        ] == "authorizing"
        async with db() as s:
            await s.execute(
                text("UPDATE workbench_resource_handoffs SET expires_at=now()")
            )
            await s.commit()

        async def finish():
            return await http.get(
                CAP + "/oauth/mcp/callback", params={"state": state, "code": state}
            )

        result = await finish()
        saved = (await http.get(ROOT + "/" + ref)).json()
        assert (
            saved["source"] == "expired"
            and saved["status"] == "completed"
            and saved["result_revision"] == 2
            and saved["authorization_id"] == request["operation_id"]
        )
        assert result.headers["location"].endswith(
            "handoff="
            + ref
            + "&asset="
            + saved["asset_id"]
            + "&operation="
            + request["operation_id"]
        )
        assert (await finish()).headers["location"] == result.headers["location"]
        assert len(provider.grants) == 1
        assert (await http.get(url(data["session_id"]))).json()["revision"] == data[
            "selection_revision"
        ]


async def test_repair_returns_to_the_exact_operation_without_enabling_or_continuing(db):
    from test_operation_needs_db import ask, client, path
    from test_operation_needs_db import original as question

    sid, _, remote, headers = await question(db, accounts=())
    async with client(db, remote) as http:
        await ask(db, http, sid, headers)
        await ask(
            db,
            http,
            sid,
            headers,
            args=dict(operation="another", reason="Check"),
            call="different",
        )
        needs = (await http.get(path(sid))).json()["items"]
        main, other = [
            next(n for n in needs if n["demand"]["operation"] == op)
            for op in ("send", "another")
        ]
        assert main["reason"] == other["reason"] == "account"
        request = dict(
            kind="mcp",
            operation_id=str(uuid4()),
            session_id=sid,
            selection_revision=main["revision"],
            need_id=main["id"],
        )
        for invalid, code in [
            (dict(kind="skill"), 422),
            (dict(need_id=str(uuid4())), 404),
            (dict(session_id=str(uuid4())), 404),
        ]:
            assert (
                await http.post(ROOT, json={**request, **invalid})
            ).status_code == code
        first = await http.post(ROOT, json=request)
        assert first.status_code == 200, first.text
        assert (
            await http.post(ROOT, json=dict(request, need_id=other["id"]))
        ).status_code == 409
        receipt = ROOT + "/" + first.json()["reference"]
        assert first.json()["location"]["need_id"] == main["id"]
        second = await http.post(
            ROOT, json=dict(request, operation_id=str(uuid4()), need_id=other["id"])
        )
        assert second.json()["location"]["need_id"] == other["id"]
        create = (
            "/api/workbench/method-skill-center/connections?handoff="
            + first.json()["reference"]
        )
        connected = await http.post(create, json=body().model_dump(mode="json"))
        assert connected.status_code == 201, connected.text
        saved = (await http.get(receipt)).json()
        assert (
            saved["status"] == "completed"
            and saved["location"]["need_id"] == main["id"]
        )
        assert (await http.get(ROOT + "/" + second.json()["reference"])).json()[
            "status"
        ] == "open"
        refreshed = (await http.get(path(sid))).json()["items"]
        match = next(n for n in refreshed if n["id"] == main["id"])
        assert (
            match["status"] == "open"
            and len(match["options"]) == 1
            and not match["options"][0]["selected"]
        )
        assert not next(n for n in refreshed if n["id"] == other["id"])["options"]
        assert (await http.get(url(sid))).json()["tools"] == []
        decline = await http.post(
            path(sid) + "/" + main["id"],
            json=dict(
                action="decline", decision_id=str(uuid4()), revision=match["revision"]
            ),
        )
        assert decline.status_code == 200
        assert (await http.get(receipt)).json()["source"] == "closed"
        assert (
            await http.post(ROOT, json=dict(request, operation_id=str(uuid4())))
        ).status_code == 409
        assert not remote.calls
        async with db() as s:
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_turn_requests"))
                == 1
            )
            assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))
