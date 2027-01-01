"""Author-scoped candidate, independent expectation and idempotent adoption."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import Response
from httpx import ASGITransport, AsyncClient
from program_draft_fixture import decision, fields
from sqlalchemy import text
from test_draft_trials_db import DRAFTS, example, query
from test_formal_method_use_routes_db import application
from test_formal_script_execution_db import TARIFF
from test_program_trials_db import PATH
from test_registry_source_tasks_db import setup
from test_resource_specialties_db import BANK, LOAN, released
from test_workbench_ledger_db import OTHER, OWNER
from test_workbench_ledger_db import db as db

from app.application.dto.shared_preferences import identity_digest
from app.application.errors.exceptions import ForbiddenError, UnauthorizedError
from app.application.workbench.source_tasks import drive_script
from app.domain.workbench.capabilities import digest
from app.domain.workbench.program_drafts import ProgramFields
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.models.auth import AuthUser
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.internal import center_owner, workshop_editor

ROOT = "/api/internal/v1/knowbot-runtime/program-editor/"


async def test_exchange_cannot_use_center_or_service_identity(db, monkeypatch):
    issuer = "https://identity.example.test"
    claims = dict(
        iss=issuer, sub="writer", azp="lab", owner="members", tokenType="access-token"
    )
    proof = identity_digest(issuer, "writer")
    provider = AsyncMock()
    provider.verify_access_token.return_value = claims
    settings = center_owner.get_settings().model_copy(
        update=dict(
            knowservice_user_audience="center",
            knowlab_user_audience="lab",
            web_casdoor_client_id="bench",
            web_casdoor_organizations="members",
        )
    )
    monkeypatch.setattr(center_owner, "_provider", lambda: provider)
    monkeypatch.setattr(center_owner, "get_settings", lambda: settings)
    monkeypatch.setattr(workshop_editor, "get_settings", lambda: settings)
    async with db.begin() as s:

        async def actor(token="Bearer test", key=proof):
            return await workshop_editor.author(s, Response(), token, key)

        with pytest.raises(UnauthorizedError):
            await actor("")
        with pytest.raises(ForbiddenError):
            await actor()
        user = AuthUser(
            id=UUID(OWNER),
            issuer=issuer,
            subject="writer",
            surface="web",
            active=True,
            organization="members",
        )
        s.add(user)
        await s.flush()
        assert await actor() == OWNER
        provider.verify_access_token.assert_awaited_with("test", audience="bench")
        with pytest.raises(ForbiddenError):
            await center_owner.owner(Response(), s, "Bearer test", proof)
        with pytest.raises(ForbiddenError):
            await actor(key="other")
        for key, value in [
            ("azp", "center"),
            ("azp", "testrun"),
            ("isForbidden", True),
            ("owner", "staff"),
            ("tokenType", "id-token"),
        ]:
            provider.verify_access_token.return_value = {**claims, key: value}
            with pytest.raises(ForbiddenError):
                await actor()
        provider.verify_access_token.return_value = claims
        user.active = False
        await s.flush()
        with pytest.raises(ForbiddenError):
            await actor()


async def test_tool_scope_and_personal_decisions_are_disjoint(db):
    _, _, service, _ = await setup(db, "script")
    app = application(db, service)
    app.dependency_overrides[workshop_editor.author] = lambda: OWNER
    work = ROOT + str(uuid4()) + "/"
    values = fields(example())
    payload = dict(action="save", body=dict(revision=0, origin=None, fields=values))
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://127.0.0.1"
    ) as web:
        ids = [str(uuid4()), str(uuid4())]
        responses = await asyncio.gather(
            *(web.post(work + i, json=payload) for i in ids)
        )
        assert sorted(r.status_code for r in responses) == [200, 409], responses
        winner = next(r for r in responses if r.is_success).json()
        assert winner["request_digest"] == digest(payload)
        key = winner["draft_id"]
        path = work + key
        row = winner["result"]
        assert (await web.post(path, json=payload)).json() == winner
        assert (
            await web.post("http://testserver" + path, json=payload)
        ).status_code == 404
        assert (
            await web.post(ROOT + str(uuid4()) + "/" + key, json={"action": "open"})
        ).json()["result"] is None
        app.dependency_overrides[workshop_editor.author] = lambda: OTHER
        assert (await web.post(path, json={"action": "open"})).json()["result"] is None
        app.dependency_overrides[workshop_editor.author] = lambda: OWNER
        assert (await web.get(DRAFTS[:-1])).json()["items"] == []
        assert (await web.get(DRAFTS + key)).status_code == 404
        assert (await web.put(DRAFTS + key, json=payload["body"])).status_code == 409
        assert (
            await web.post(DRAFTS + key + "/decisions", json=decision(row))
        ).status_code == 404
        assert (await web.post(path, json=decision(row))).status_code == 422
        assert (await web.post(path, json=decision(row, "discard"))).json()["result"][
            "fields"
        ] is None
        assert (await web.post(path, json=payload)).status_code == 409
        personal = str(uuid4())
        assert (await web.put(DRAFTS + personal, json=payload["body"])).is_success
        assert (await web.post(work + personal, json={"action": "open"})).json()[
            "result"
        ] is None
        assert (await web.post(work + personal, json=payload)).status_code == 409
        assert (await web.get(DRAFTS + personal)).json()["fields"] == values


@pytest.mark.parametrize("multiple", [False, True])
async def test_adoption_matches_only_original_successful_trial_and_binding(
    db, multiple
):
    _, _, service, executor = await setup(db, "script")
    app = application(db, service)
    app.dependency_overrides[classification_client] = lambda: SimpleNamespace(
        refresh=AsyncMock(return_value=released())
    )
    app.dependency_overrides[workshop_editor.author] = lambda: OWNER
    key = str(uuid4())
    path = ROOT + str(uuid4()) + "/" + key
    async with AsyncClient(
        transport=ASGITransport(app), base_url="http://127.0.0.1"
    ) as web:

        async def send(action, **kwargs):
            data = dict(action=action, **kwargs)
            reply = await web.post(path, json=data)
            assert reply.status_code == 200, reply.text
            assert reply.json()["request_digest"] == digest(data)
            return reply.json()["result"]

        form = ProgramFields.model_validate(fields(example())).model_dump(mode="json")
        form["launch"]["classification"] = dict(
            classification_revision=3, service_industries=[BANK], specialties=[LOAN]
        )
        if multiple:
            form = dict(
                form,
                alternatives=[
                    dict(
                        kind="function",
                        name="other",
                        bindings=[dict(field="to", target="to")],
                        result_field=None,
                    )
                ],
            )
        report = await send(
            "inspect",
            body=dict(
                candidate_id=str(uuid4()),
                revision=1,
                filename=None,
                content=form["content"],
            ),
        )
        assert report["status"] == "parsed"
        row = await send("save", body=dict(revision=0, fields=form, origin=None))
        assert await send("open") == row
        candidate = await send("candidate", **query(row))
        source = candidate["source"]
        assert candidate["program_access"]["data_transfer"] == dict(
            destination=TARIFF.destination,
            argument_fields=["to"],
            purpose=source["program_contract"]["purpose"],
        )
        pin = dict(query(row), draft_id=key, digest=source["digest"])
        trial = str(uuid4())
        sample = dict(
            pin,
            trial_id=trial,
            arguments={"to": "office"},
            expected={"receipt": "office"},
        )
        if multiple:
            sample["entry_key"] = "script_file"
        offer = await send("review_trial", body=sample)
        approval = dict(sample, basis=offer["basis"])
        assert (await web.post(PATH + "/review", json=sample)).status_code == 404
        run = await send("approve_trial", body=approval)
        assert run["state"] == "queued"
        assert (await web.get(PATH, params=pin)).status_code == 404
        assert (await web.get(PATH, params=dict(pin, before=trial))).status_code == 404
        exact = dict(pin, trial_id=trial)
        usage = await web.get(PATH, params=exact)
        assert usage.status_code == 200 and not usage.json()["can_stop"]
        assert (
            await web.get(PATH, params=dict(exact, trial_id=str(uuid4())))
        ).status_code == 404
        assert (
            await web.post(
                PATH + "/" + trial + "/stop", params=pin, json={"attempt_id": None}
            )
        ).status_code == 404
        assert (await web.post(PATH, json=approval)).status_code == 409
        proof = dict(
            trial_id=trial,
            digest=source["digest"],
            tool_revision=2,
            entry="script_file"
            if multiple
            else source["program_contract"]["entrypoint"]["path"],
            binding_digest="sha256:" + "a" * 64,
        )
        request = dict(query(row), operation_id=str(uuid4()), review=proof)
        assert await send("check_adoption", **request) is None
        assert (
            await web.post(path, json=dict(action="adopt", **request))
        ).status_code == 409
        async with db() as s:
            svc = service(WorkbenchRepository(s))
            await drive_script(svc, run["task_id"])
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, run["task_id"])
            assert len(executor.calls) == 1
        result = await send("trials", body=pin, operation=trial)
        assert result["comparison"] == "matched" and result["source"] == pin
        for change in [
            dict(digest="sha256:" + "0" * 64),
            dict(trial_id=str(uuid4())),
            dict(entry="function:other"),
        ]:
            wrong = {**request, "action": "adopt", "review": {**proof, **change}}
            assert (await web.post(path, json=wrong)).status_code in (404, 409)
        first, duplicate = await asyncio.gather(
            *(send("adopt", **request) for _ in range(2))
        )
        assert first == duplicate == await send("check_adoption", **request)
        assert first["saved"]["version"] == 1 and not first["fields"]
        assert first["saved"]["digest"] == source["digest"]
        assert "classification" not in str(source["program_contract"])
        assert "classification" not in str(first["saved"])
        [tag] = first["classifications"].values()
        assert tag["affiliations"] == {BANK: [LOAN]}
        assert (await web.get(PATH, params=exact)).json() == result
        for action in ("adopt", "check_adoption"):
            for change in [
                dict(tool_revision=3),
                dict(binding_digest="sha256:" + "b" * 64),
            ]:
                changed = {**request, "action": action, "review": {**proof, **change}}
                assert (await web.post(path, json=changed)).status_code == 409
        async with db() as s:
            assert (
                await s.scalar(text("SELECT count(*) FROM workbench_registry_sources"))
                == 2
            )
            assert len(executor.calls) == 1
