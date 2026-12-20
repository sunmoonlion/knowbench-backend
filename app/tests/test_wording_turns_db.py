"""Only the approved description may leave. Captions change neither capability nor payer."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from model_connection_fixture import register_model
from sqlalchemy import text
from test_capabilities_db import TOOLS, Remote, body, service
from test_capability_routes_db import application, principal
from test_instruction_requests_db import ROUTE
from test_instruction_runner_db import drive, stack
from test_operation_labels_db import PRIVATE, edit
from test_public_operations_db import ROOT, publish
from test_service_answers_db import engine
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.formal_methods import FormalMethods
from app.application.workbench.operation_labels import correct_private
from app.application.workbench.public_wording import schedule
from app.application.workbench.wording_turns import result
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound
from app.domain.workbench.instruction_requests import leaf_responses_body
from app.domain.workbench.operation_labels import Correction
from app.domain.workbench.wording_turn import MaintenanceGrant, WordingTurn
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints import capability_routes as routes
from app.interfaces.http.middleware.auth import get_web_current_user

WORDS = {"title": "查询发件状态", "purpose": "查看发送进度", "category": "通信"}


def configured(repo):
    svc = service(repo)
    svc.instruction_service = engine
    return svc


async def prepare(db, *, cipher, patch, case):
    await publish(db, patch, TOOLS)
    _, sandbox, _ = await seed(db)
    remote = Remote()
    remote.tools = [PRIVATE]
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
        asset = await service(repo, remote).create_connection(OWNER, body())

    @asynccontextmanager
    async def host():
        async with db() as session:
            yield await engine(FormalMethods(WorkbenchRepository(session)), OWNER)

    if case == "public":

        async def poll():
            async with db() as session:
                return await schedule(configured(WorkbenchRepository(session)))

        assert not await poll()
        now = datetime.now(UTC)
        grant = MaintenanceGrant(
            grant_id=uuid4(),
            owner=UUID(OWNER),
            sandbox=UUID(sandbox),
            provider=ROUTE.provider,
            model=ROUTE.model,
            base_url=ROUTE.base_url,
            credential_id=UUID(str(cred["id"])),
            credential_revision=1,
            currency="CNY",
            maximum=Decimal("0.000001"),
            valid_from=now - timedelta(minutes=5),
            expires=now + timedelta(minutes=15),
        )
        patch.setattr(WorkbenchRepository, "maintenance_grant", lambda _: grant)
        assert not await poll()
        grant = grant.model_copy(update={"maximum": Decimal("100000")})
        assert sorted(await asyncio.gather(poll(), poll())) == [False, True]
        assert not await poll()
        async with db() as session:
            task = str(
                await session.scalar(
                    text(
                        "SELECT id FROM workbench_tasks WHERE pack_source='mcp-wording'"
                    )
                )
            )
        content = TOOLS[0]
    else:
        app = application(db, remote)

        async def access():
            async with db() as session:
                yield configured(WorkbenchRepository(session))

        app.dependency_overrides[routes.method_read_service] = access
        path = f"{ROOT}/connections/{asset['id']}/operations/wording"
        params = dict(
            revision=1, name=PRIVATE["name"], descriptor_digest=digest(PRIVATE)
        )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as http:
            app.dependency_overrides[get_web_current_user] = lambda: principal(OTHER)
            assert (await http.get(path, params=params)).status_code == 404
            app.dependency_overrides[get_web_current_user] = lambda: principal(OWNER)
            review = await http.get(path, params=params)
            assert review.status_code == 200, review.text
            price = review.json()
            assert (
                price["description"] == PRIVATE["description"]
                and price["payer"] == "personal_external"
            )
            cmd = dict(**params, operation_id=str(uuid4()), basis=price["basis"])
            assert (
                await http.post(path, json={**cmd, "basis": "a" * 64})
            ).status_code == 409
            assert (
                await http.post(path, json={**cmd, "model": "other"})
            ).status_code == 422
            async with db() as session:
                assert not await session.scalar(
                    text("select count(*) from workbench_tasks")
                )
            replies = await asyncio.gather(
                http.post(path, json=cmd), http.post(path, json=cmd)
            )
            assert all(r.status_code == 200 for r in replies), [r.text for r in replies]
            receipt = replies[0].json()
            assert (
                receipt
                == replies[1].json()
                == (await http.get(path, params=params)).json()
            )
            assert receipt["meter"] == "not_called"
            assert (
                await http.post(path, json={**cmd, "operation_id": str(uuid4())})
            ).status_code == 409
            task = receipt["task_id"]
        content = PRIVATE
    async with host() as svc:
        t = await svc.repo.get_task(task)
        snap = WordingTurn.load(t)
        assert t["project_id"] is t["environment_id"] is t["project_root"] is None
        assert not remote.calls
        assert content["description"] not in json.dumps(t["pack_snapshot"])
        assert (
            await svc.repo.session.scalar(
                text(
                    "SELECT count(*) FROM workbench_commands WHERE payload->>'task_id'=:id"
                ),
                {"id": task},
            )
            == 1
        )
        web = WorkbenchRepository(svc.repo.session, browser_view=True)
        with pytest.raises(NotFound):
            await web.get_task(task, owner_actor_id=OWNER)
        with pytest.raises(NotFound):
            await web.get_session(str(t["session_id"]), owner_actor_id=OWNER)
    wire = leaf_responses_body(
        snap.job(content["description"]), ROUTE.model, ROUTE.output_tokens
    )
    wire["input"] = wire["input"][1:]
    return host, task, cred, wire


@pytest.mark.parametrize(
    "case",
    [
        "private",
        "public",
        "revoked",
        "changed",
        "empty",
        "before",
        "reprovisioned",
        "reprovisioned_late",
    ],
)
async def test_bounded_wording(db, monkeypatch, case):
    cipher = Fernet(Fernet.generate_key())
    s = await stack(
        db,
        setup_case=prepare,
        cipher=cipher,
        patch=monkeypatch,
        case=case,
        result=WORDS if case != "empty" else {k: "" for k in WORDS},
    )
    s.driver.credential_cipher = cipher
    s.units.ready = True

    async def withdraw():
        async with db() as session:
            repo = WorkbenchRepository(session)
            task = await repo.get_task(s.task)
            snap = WordingTurn.load(task)
            await session.commit()
            if case == "changed":
                await correct_private(
                    configured(repo),
                    OWNER,
                    str(snap.account),
                    Correction.model_validate(edit(PRIVATE)),
                )
            else:
                async with session.begin():
                    await session.execute(
                        text(
                            "UPDATE workbench_capability_assets SET status='disabled' WHERE id=:id"
                        ),
                        dict(id=snap.account),
                    )

    if case in ("revoked", "changed"):
        s.units.after_claim = withdraw
    if case == "before":
        await withdraw()

    async def reprovision():
        async with db.begin() as session:
            await session.execute(
                text("""
              UPDATE workbench_sandboxes SET provision_revision=gen_random_uuid()
              WHERE owner_actor_id=:owner AND id=:sandbox
            """),
                dict(owner=OWNER, sandbox=s.sandbox),
            )

    if case == "reprovisioned":
        await reprovision()
    elif case == "reprovisioned_late":
        s.units.after_claim = reprovision
    await drive(s)
    async with s.host() as svc:
        task = await svc.repo.get_task(s.task)
        snap = WordingTurn.load(task)
        receipt = await result(svc.repo, task)
        if case in ("before", "reprovisioned"):
            assert not s.provider_requests and receipt.meter == "not_called"
            return
        assert receipt.meter == "measured" and receipt.estimated
        (outgoing,) = s.provider_requests
        content = TOOLS[0] if case == "public" else PRIVATE
        assert json.loads(outgoing["input"][1]["content"][0]["text"]) == {
            "description": content["description"],
            "name": content["name"],
        }
        assert len(outgoing["input"]) == 2 and not outgoing.get("tools")
        labels = (
            await svc.repo.session.execute(
                text("SELECT source,connection_id,title FROM workbench_mcp_labels")
            )
        ).all()
        if case in ("revoked", "changed", "empty", "reprovisioned_late"):
            assert receipt.state == "unchanged"
            assert [r.source for r in labels] == (
                ["owner"] if case == "changed" else []
            )
        else:
            assert receipt.state == "saved"
            (row,) = labels
            assert row.title == WORDS["title"] and row.source == "model"
            assert (row.connection_id is None) == (case == "public")
            if case == "private":
                before = await svc.repo.wording_history(OWNER, snap.account, 1)
                assert snap.request.descriptor_digest in before
                await svc.repo.session.execute(
                    text(
                        "UPDATE workbench_capability_assets SET revision=2 WHERE id=:id"
                    ),
                    {"id": snap.account},
                )
                after = await svc.repo.wording_history(OWNER, snap.account, 2)
                assert snap.request.descriptor_digest not in after
