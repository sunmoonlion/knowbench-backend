"""The only bytes released are the ones the author saw. No automatic adoption."""

import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from model_connection_fixture import disable_model, register_model
from program_draft_fixture import fields
from sqlalchemy import text
from test_capability_routes_db import application, principal
from test_direct_registry_db import DRAFTS
from test_instruction_requests_db import ROUTE
from test_instruction_runner_db import drive, stack
from test_program_environment_requests_db import draft
from test_service_answers_db import engine, service
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.formal_methods import FormalMethods
from app.domain.workbench.errors import NotFound
from app.domain.workbench.instruction_requests import leaf_responses_body
from app.domain.workbench.program_assistance import ProgramTurn
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints.capability_dependencies import method_read_service
from app.interfaces.http.middleware.auth import get_web_current_user

CODE = {"code": "count=25", "changes": "按样例输入", "questions": "每箱容量？"}
EXPLANATION = {
    "purpose": "计算件数",
    "parameters": "输入数量",
    "limitations": "正整数",
    "questions": "",
}
ORIGINAL = "# private above\ncount=24\n# private below"
REQUEST = "每箱最多装十二件"


@asynccontextmanager
async def browser(db, actor=OWNER):
    app = application(db, None)

    async def access():
        async with db() as session:
            yield service(WorkbenchRepository(session))

    app.dependency_overrides[method_read_service] = access
    app.dependency_overrides[get_web_current_user] = lambda: principal(actor)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


async def reviewed(db, *, cipher, action, identifier):
    _, sandbox, _ = await seed(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            cred = await register_model(
                repo,
                owner_actor_id=OWNER,
                provider=ROUTE.provider,
                model_names=[ROUTE.model],
                sandbox_id=sandbox,
                base_url=ROUTE.base_url,
                cipher=cipher,
            )

    @asynccontextmanager
    async def host():
        async with db() as session:
            yield await engine(FormalMethods(WorkbenchRepository(session)), OWNER)

    path = f"{DRAFTS}/{identifier}"
    url = path + "/assistance"
    original = fields(draft("3.13"))
    original.update(
        content="" if action == "compose" else ORIGINAL, purpose="", manual=["name"]
    )
    async with browser(db) as client:
        saved = await client.put(
            path, json=dict(revision=0, origin=None, fields=original)
        )
        assert saved.status_code == 200, saved.text
        row = saved.json()
        line = None if action == "compose" else 2
        request = dict(
            revision=1,
            stamp=row["stamp"],
            action=action,
            first_line=line,
            last_line=line,
            include_interface=False,
            requirements="" if action == "explain" else REQUEST,
        )
        assert (await client.get(url)).json() is None
        assert (
            await client.post(url + "/review", json={**request, "owner": OTHER})
        ).status_code == 422
        assert (
            await client.post(url + "/review", json={**request, "last_line": 99999})
        ).status_code in (409, 422)
        quote = await client.post(url + "/review", json=request)
        assert quote.status_code == 200, quote.text
        offer = quote.json()
        material = {"action": action}
        if action != "compose":
            material.update(excerpt="count=24")
        if action != "explain":
            material.update(requirements=REQUEST)
        assert offer["material"] == material and offer["role"] == "executor"
        command = dict(**request, operation_id=str(uuid4()), basis=offer["basis"])
        assert (
            await client.post(url, json={**command, "include_interface": True})
        ).status_code == (422 if action == "explain" else 409)
        assert (
            await client.post(url, json={**command, "stamp": "e" * 64})
        ).status_code == 409
        assert (
            await client.post(url, json={**command, "basis": "0" * 64})
        ).status_code == 409
        async with db() as session:
            assert not await session.scalar(
                text("select count(*) from workbench_tasks")
            )
    return host, cred, url, request, command, material


async def prepare(db, *, cipher, action, identifier, deferred=False):
    host, cred, url, request, command, material = await reviewed(
        db, cipher=cipher, action=action, identifier=identifier
    )
    async with browser(db) as client:
        if deferred:
            path = url + "/explanation"
            grant = dict(action="allow", approval=command)
            pair = await asyncio.gather(
                client.post(path, json=grant), client.post(path, json=grant)
            )
            assert all(r.status_code == 200 for r in pair), [r.text for r in pair]
            consent = pair[0].json()
            assert pair[1].json() == consent and consent["status"] == "allowed"
            assert "material" not in consent["offer"] and "count=24" not in json.dumps(
                consent
            )
            assert (
                await client.post(path, json=dict(action="check", operation_id=None))
            ).json() == consent
            assert (await client.post(url, json=command)).status_code == 409
            assert (await client.get(url)).json() is None
            open_draft = dict(
                action="complete",
                **{k: command[k] for k in ("operation_id", "revision", "stamp")},
            )
            pair = await asyncio.gather(
                client.post(path, json=open_draft), client.post(path, json=open_draft)
            )
            assert all(r.status_code == 200 for r in pair), [r.text for r in pair]
            assert (
                pair[0].json() == pair[1].json() and pair[0].json()["status"] == "used"
            )
            assert pair[0].json()["receipt"] == (await client.get(url)).json()
        both = await asyncio.gather(
            client.post(url, json=command), client.post(url, json=command)
        )
        assert all(r.status_code == 200 for r in both), [r.text for r in both]
        result = both[0].json()
        assert result == both[1].json() == (await client.get(url)).json()
        assert result["meter"] == "not_called"
        assert (
            await client.post(url, json={**command, "operation_id": str(uuid4())})
        ).status_code == 409
        assert (await client.post(url + "/review", json=request)).json() == result
        task = result["task_id"]
    async with host() as svc:
        info = await svc.repo.get_task(task)
        snap = ProgramTurn.load(info)
        quote, job = await svc.authority(OWNER, info, snap.origin)
        assert job == snap.job(material) and quote["caller"] == snap.origin
        assert "count=24" not in json.dumps(info["pack_snapshot"])
        assert info["project_id"] is info["environment_id"] is None
        web = WorkbenchRepository(svc.repo.session, browser_view=True)
        with pytest.raises(NotFound):
            await web.get_task(task, owner_actor_id=OWNER)
    wire = leaf_responses_body(snap.job(material), ROUTE.model, ROUTE.output_tokens)
    wire["input"] = wire["input"][1:]
    return host, task, cred, wire


@pytest.mark.parametrize(
    "case",
    [
        "compose",
        "revise",
        "explain",
        "dismiss",
        "tampered",
        "before",
        "late",
        "revoked",
        "reprovisioned",
        "shortfall",
    ],
)
async def test_program_assistance(db, case):
    cipher = Fernet(Fernet.generate_key())
    action = (
        "explain"
        if case in {"explain", "tampered"}
        else "compose"
        if case == "compose"
        else "revise"
    )
    outputs = (
        {**EXPLANATION, "code": "pass"}
        if case == "tampered"
        else EXPLANATION
        if action == "explain"
        else CODE
    )
    identifier = uuid4()
    path = f"{DRAFTS}/{identifier}"
    url = path + "/assistance"
    s = await stack(
        db,
        setup_case=prepare,
        cipher=cipher,
        action=action,
        identifier=identifier,
        result=outputs,
    )
    s.driver.credential_cipher = cipher
    s.units.ready = True

    async def change():
        async with browser(db) as c:
            saved = (await c.get(path)).json()
            res = await c.put(
                path,
                json=dict(
                    revision=1,
                    origin=None,
                    fields={**saved["fields"], "name": "另一个窗口"},
                ),
            )
            assert res.status_code == 200

    if case == "late":
        s.units.after_claim = change
    if case == "before":
        await change()
    if case == "revoked":
        async with s.host() as svc, svc.repo.transaction():
            await disable_model(svc.repo, OWNER, s.cred["id"])
    if case == "reprovisioned":
        async with db.begin() as session:
            await session.execute(
                text(
                    "UPDATE workbench_sandboxes SET provision_revision=gen_random_uuid() WHERE owner_actor_id=:owner AND id=:id"
                ),
                dict(owner=OWNER, id=s.sandbox),
            )
    if case == "shortfall":
        async with db.begin() as session:
            await session.execute(
                text(
                    """UPDATE workbench_tasks SET budget=jsonb_set(budget,'{limit}','"0.000001"') WHERE id=:id"""
                ),
                dict(id=s.task),
            )
    await drive(s)
    async with browser(db, OTHER) as other:
        assert (await other.get(url)).status_code == 404
    async with browser(db) as client:
        receipt = (await client.get(url)).json()
        assert (
            await client.get(url, params={"operation": receipt["operation_id"]})
        ).json() == receipt
        assert (
            await client.get(url, params={"before": receipt["operation_id"]})
        ).json() is None
        saved = (await client.get(path)).json()
        original = saved["fields"]
        assert (
            original["content"] == ("" if action == "compose" else ORIGINAL)
            and original["purpose"] == ""
        )
        if case in {"before", "revoked", "reprovisioned", "shortfall"}:
            assert not s.provider_requests and receipt["meter"] == "not_called"
            assert receipt["state"] == "failed" and not s.units.ops
            return
        assert receipt["meter"] == "measured" and receipt["estimated"], (
            receipt["state"],
            bool(receipt["attempt_id"]),
            len(s.turns),
            len(s.provider_requests),
        )
        (outgoing,) = s.provider_requests
        assert not outgoing.get("tools") and "private above" not in json.dumps(outgoing)
        if case == "tampered":
            assert receipt["state"] == "failed" and receipt["proposal"] is None
            return
        assert receipt["proposal"] == outputs and receipt["state"] == "ready"
        endpoint = url + "/" + receipt["operation_id"] + "/decisions"
        choice = dict(
            action="dismiss" if case == "dismiss" else "adopt",
            decision_id=str(uuid4()),
            proposal_digest=receipt["proposal_digest"],
            stamp=saved["stamp"],
            revision=saved["revision"],
        )
        assert (
            await client.post(endpoint, json={**choice, "proposal_digest": "0" * 64})
        ).status_code == 409
        if case == "late":
            assert (
                not receipt["current"]
                and (await client.post(endpoint, json=choice)).status_code == 409
            )
            assert (await client.get(path)).json() == saved
            return
        decision = await client.post(endpoint, json=choice)
        assert decision.status_code == 200, decision.text
        assert decision.json() == (await client.post(endpoint, json=choice)).json()
        assert (
            await client.post(endpoint, json={**choice, "decision_id": str(uuid4())})
        ).status_code == 409
        now = (await client.get(path)).json()
        assert not now["saved"]
        if case == "dismiss":
            assert now == saved and decision.json()["state"] == "dismissed"
        else:
            assert now["revision"] == 2 and decision.json()["state"] == "adopted"
            expected = {**original}
            if action == "explain":
                expected.update(purpose=outputs["purpose"], manual=["name", "purpose"])
            else:
                expected.update(
                    content=CODE["code"]
                    if action == "compose"
                    else ORIGINAL.replace("24", "25")
                )
            assert now["fields"] == expected
        assert len(s.provider_requests) == 1
        async with db() as session:
            for table in ("workbench_calls", "workbench_registry_sources"):
                assert not await session.scalar(text("select count(*) from " + table))


@pytest.mark.parametrize(
    "purpose,manual", [("手填说明", ["purpose"]), ("", []), ("", ["purpose"])]
)
async def test_existing_description_never_starts_inference(
    db, purpose, manual, monkeypatch
):
    async def unexpected_quote(*args, **kwargs):
        pytest.fail("A known purpose must skip even the rate lookup")

    monkeypatch.setattr(
        "app.application.workbench.program_assistance.executor_quote", unexpected_quote
    )
    path = f"{DRAFTS}/{uuid4()}"
    url = path + "/assistance"
    original = fields(draft("3.13"))
    original.update(
        content=ORIGINAL if manual else '"""已有说明"""\n' + ORIGINAL,
        purpose=purpose,
        manual=manual,
    )
    async with browser(db) as client:
        a = await client.put(path, json=dict(origin=None, revision=0, fields=original))
        assert a.status_code == 200
        request = dict(
            revision=1,
            stamp=a.json()["stamp"],
            action="explain",
            first_line=1,
            last_line=2,
            requirements="",
            include_interface=False,
        )
        for endpoint, body in (
            (url + "/review", request),
            (url, dict(**request, basis="0" * 64, operation_id=str(uuid4()))),
        ):
            result = await client.post(endpoint, json=body)
            assert result.status_code == 409
        assert (await client.get(url)).json() is None
        assert (await client.get(path)).json() == a.json()
