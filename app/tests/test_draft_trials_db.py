"""A sample approval names the actual unregistered bytes and never creates an asset."""

import asyncio
import base64
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from program_control_fixture import withdraw
from program_draft_fixture import decision, fields
from sqlalchemy import text
from test_formal_method_use_routes_db import application
from test_program_contracts import program_contract
from test_program_trials_db import PATH, review
from test_registry_source_tasks_db import setup
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db
from test_workbench_routes import principal

from app.application.workbench.source_tasks import drive_script
from app.domain.workbench.registry_sources import SourceDraft
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.middleware import auth

DRAFTS = "/api/workbench/method-skill-center/program-drafts/"
USAGE = "/api/workbench/method-skill-center/usage/"


def example():
    return SourceDraft(
        kind="script",
        name="Office",
        content="print('private-candidate-123')",
        program_contract=program_contract(
            {"to": {"type": "string"}}, {"receipt": {"type": "string"}}
        ),
    )


async def save(web, path, values, revision=0, origin=None):
    result = await web.put(
        path, json=dict(revision=revision, fields=values, origin=origin)
    )
    assert result.status_code == 200, result.text
    return result.json()


def query(row):
    return dict(revision=row["revision"], stamp=row["stamp"])


async def sample(web, path, row):
    reply = await web.get(path + "/candidate", params=query(row))
    assert reply.status_code == 200, reply.text
    assert "private-candidate" not in reply.text
    pin = dict(
        query(row), draft_id=row["draft_id"], digest=reply.json()["source"]["digest"]
    )
    body = await review(
        web,
        dict(
            pin,
            trial_id=str(uuid4()),
            arguments={"to": "office"},
            expected={"receipt": "office"},
        ),
    )
    return pin, body


async def test_trial_without_registration_then_exact_version_and_history(db):
    _, req, service, executor = await setup(db, "script")
    app = application(db, service)
    program = example()
    path = DRAFTS + str(
        req.source_id
    )  # Deliberate collision with a real program identifier.
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://testserver"
    ) as web:
        row = await save(web, path, fields(program))
        pin, body = await sample(web, path, row)
        assert pin["digest"] == program.content_digest()
        assert (await web.post(PATH, json=dict(body, version=1))).status_code == 422
        assert (
            await web.post(PATH, json=dict(body, digest=req.digest))
        ).status_code == 409
        assert not executor.calls
        first, second = await asyncio.gather(
            *(web.post(PATH, json=body) for _ in range(2))
        )
        assert first.status_code == second.status_code == 200, first.text
        assert first.json() == second.json()
        trial = first.json()
        assert trial["source"] == pin and trial["state"] == "queued"
        key = dict(pin, trial_id=body["trial_id"])
        tid = trial["task_id"]
        used = (await web.get(USAGE + tid)).json()
        assert (
            used["draft"] == pin
            and used["asset_id"] is None
            and used["version"] is None
        )
        assert used["authority"] == "draft"
        assert (
            await web.get(PATH, params=dict(key, source_id=str(req.source_id)))
        ).status_code == 422
        assert (await web.get(PATH, params=dict(key, revision=2))).status_code == 404
        app.dependency_overrides[auth.get_web_current_user] = lambda: principal(OTHER)
        assert (
            await web.get(path + "/candidate", params=query(row))
        ).status_code == 404
        assert (await web.get(PATH, params=key)).status_code == 404
        app.dependency_overrides[auth.get_web_current_user] = lambda: principal(OWNER)
        seen = []

        async def prepare(owner, run, body):
            seen.append(base64.b64decode(body["files"][0]["data_base64"]).decode())

        executor.prepare = prepare
        async with db() as s:
            repo = WorkbenchRepository(s)
            svc = service(repo)
            await drive_script(svc, tid)
            assert seen == [program.content]
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_registry_sources"))
                == 1
            )
            call = await repo.capability_call(OWNER, executor.calls[0])
            assert (
                call["registration_id"] is None and call["registration_digest"] is None
            )
            assert "private-candidate" not in str(call)
            assert "private-candidate" not in str(await repo.get_task(tid))
        # Registration erases the working bytes. A launched call still has its own evidence.
        cmd = decision(row)
        for _ in range(2):
            closed = await web.post(path + "/decisions", json=cmd)
            assert closed.status_code == 200, closed.text
            assert closed.json()["saved"]["digest"] == pin["digest"]
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_registry_sources"))
                == 2
            )
        history = await web.get(PATH, params=key)
        assert history.json()["comparison"] == "matched", history.text
        assert history.json()["source"] == pin
        assert (await web.post(PATH, json=body)).json() == history.json()
        assert (
            await web.get(path + "/candidate", params=query(row))
        ).status_code == 409
        detail = await web.get(USAGE + executor.calls[0])
        assert (
            detail.json()["draft"] == pin
            and detail.json()["trial_id"] == body["trial_id"]
        )
        assert "private-candidate" not in detail.text and len(executor.calls) == 1


@pytest.mark.parametrize("phase", ["approval", "queued", "prepared", "closed"])
async def test_changed_draft_does_not_launch_or_rebind(db, phase):
    _, _, service, executor = await setup(db, "script")
    path = DRAFTS + str(uuid4())
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as web:
        values = fields(example())
        row = await save(web, path, values)
        pin, body = await sample(web, path, row)
        changed = dict(values, purpose="Different purpose, unchanged source bytes")
        if phase == "approval":
            newer = await save(web, path, changed, revision=1)
            assert (await web.post(PATH, json=body)).status_code == 409
            assert (await web.get(PATH, params=pin)).json() is None
            latest, other = await sample(web, path, newer)
            assert latest["digest"] == pin["digest"] and latest["stamp"] != pin["stamp"]
            assert (await web.post(PATH, json=dict(body, **latest))).status_code == 409
            assert other["basis"] != body["basis"]
            assert (await web.get(PATH, params=latest)).json() is None
            return
        initial = (await web.post(PATH, json=body)).json()
        if phase == "prepared":

            async def change_after_prepare(owner, run, body):
                await save(web, path, changed, revision=1)

            executor.prepare = change_after_prepare
        elif phase == "closed":
            assert (
                await web.post(path + "/decisions", json=decision(row, "discard"))
            ).status_code == 200
        else:
            newer = await save(web, path, changed, revision=1)
            latest, other = await sample(web, path, newer)
            assert (
                await web.post(PATH, json=dict(other, trial_id=body["trial_id"]))
            ).status_code == 409
            assert (await web.get(PATH, params=latest)).json() is None
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            await drive_script(svc, initial["task_id"])
            assert not executor.calls
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_registry_sources"))
                == 1
            )
            if phase != "prepared":
                assert await s.scalar(text("SELECT count(*) FROM workbench_calls")) == 0
        assert (
            await web.get(path + "/candidate", params=query(row))
        ).status_code == 409
        original = (await web.get(PATH, params=pin)).json()
        assert original["source"] == pin and original["actual"] is None
        if phase != "prepared":
            assert original["state"] == "failed" and original["failure"] == "authority"
        assert (await web.post(PATH, json=body)).json() == original
        assert not executor.calls


async def test_draft_trial_never_borrows_a_dedicated_environment_or_user_supplied_stamp(
    db,
):
    _, req, service, executor = await setup(db, "script")
    path = DRAFTS + str(uuid4())
    origin = req.model_dump(mode="json", include={"source_id", "version", "digest"})
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as web:
        row = await save(
            web, path, dict(fields(example()), python_version="3.12"), origin=origin
        )
        result = (await web.get(path + "/candidate", params=query(row))).json()
        assert not result["baseline"] and result["source"]["origin"] == origin
        pin = dict(
            query(row), draft_id=row["draft_id"], digest=result["source"]["digest"]
        )
        payload = dict(pin, arguments={}, trial_id=str(uuid4()))
        assert (await web.post(PATH + "/review", json=payload)).status_code >= 400
        assert (
            await web.post(PATH + "/review", json=dict(payload, stamp="0" * 64))
        ).status_code == 409
        assert (
            await web.post(
                PATH + "/review", json=dict(payload, source_id=origin["source_id"])
            )
        ).status_code == 422
        assert (await web.get(PATH, params=pin)).json() is None
        assert not executor.calls


async def test_late_draft_receipt_refuses_withdrawn_origin_but_preserves_usage(db):
    _, req, service, executor = await setup(db, "script")
    path = DRAFTS + str(uuid4())
    origin = req.model_dump(mode="json", include={"source_id", "version", "digest"})
    async with AsyncClient(
        transport=ASGITransport(application(db, service)), base_url="http://testserver"
    ) as web:
        row = await save(web, path, fields(example()), origin=origin)
        pin, body = await sample(web, path, row)
        tid = (await web.post(PATH, json=body)).json()["task_id"]
        async with db() as s:
            repo = WorkbenchRepository(s)
            svc = service(repo)
            await drive_script(svc, tid)
            assert len(executor.calls) == 1
            await withdraw(repo, OWNER, req.source_id, req.version, req.digest)
            await svc.delivery.reconcile_scripts()
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
        receipt = (await web.get(PATH, params=pin)).json()
        assert receipt["state"] == "failed" and receipt["failure"] == "authority"
        assert receipt["amount"] == "0.040000" and receipt["actual"] is None
        assert len(executor.calls) == 1
