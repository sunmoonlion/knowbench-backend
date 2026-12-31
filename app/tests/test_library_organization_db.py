"""Only the released lines can reach the owner's isolated executor."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from hashlib import sha256
from uuid import UUID, uuid4

import jsonschema
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from model_connection_fixture import register_model
from sqlalchemy import text
from test_instruction_requests_db import ROUTE
from test_instruction_runner_codex import isolated_round
from test_instruction_runner_db import drive, stack
from test_service_answers_db import engine, service
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client

from app.application.workbench.formal_methods import FormalMethods
from app.domain.organization_delivery import Account, Excerpt, Order, Pin, Quote
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.instruction_requests import leaf_responses_body
from app.infrastructure.models.auth import AuthUser
from app.infrastructure.workbench.repository import WorkbenchRepository

ROOT = "/api/internal/v1/knowbot-runtime/library-organization"
LINE = "Orion built the first observatory."
OUTPUT = {
    "items": [dict(kind="entity", value="Orion", line=2, left=None, right=None)],
    "missing": ["date"],
}
USER = Account(issuer="https://id.test", subject="test-reader")


async def test_organization_needs_a_specific_service_identity(make_client):
    async with AsyncClient(
        transport=ASGITransport(app=make_client.app), base_url="http://localhost"
    ) as client:
        for url in ("/quote", "/orders"):
            assert (await client.post(ROOT + url, json={})).status_code == 401
        assert (await client.get(ROOT + "/orders/" + str(uuid4()))).status_code == 401
        assert (
            await client.get(
                ROOT + "/orders/" + str(uuid4()), headers={"host": "testserver"}
            )
        ).status_code == 404


async def prepare(db, *, cipher, case):
    from app.application.workbench.library_organization import accept, review

    _, sandbox, _ = await seed(db)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            session.add(
                AuthUser(
                    id=UUID(OWNER),
                    issuer=USER.issuer,
                    subject=USER.subject,
                    active=True,
                    surface="web",
                    organization="local",
                )
            )
            cred = await register_model(
                repo,
                owner_actor_id=OWNER,
                provider=ROUTE.provider,
                model_names=[ROUTE.model],
                sandbox_id=sandbox,
                base_url=ROUTE.base_url,
                cipher=cipher,
            )
    async with db() as session:
        svc = service(WorkbenchRepository(session))
        async with svc.repo.transaction():
            offer = await review(svc, Quote(account=USER, characters=len(LINE)))
            assert offer.role == "executor" and offer.payer == "personal_external"
            assert not await session.scalar(
                text("SELECT count(*) FROM workbench_tasks")
            )
    pin = Pin(
        first=2,
        last=2,
        material=uuid4(),
        head=1,
        version=1,
        original="4" * 64,
        reading=uuid4(),
        edition=1,
        digest="a" * 64,
        excerpt=sha256(LINE.encode()).hexdigest(),
    )
    order = Order(
        operation_id=uuid4(),
        revision=1,
        account=USER,
        basis=offer.basis,
        approval="c" * 64,
        pin=pin,
        ceiling=offer.maximum,
    )
    case["order"] = order

    async def post(body):
        async with db() as session:
            return await accept(service(WorkbenchRepository(session)), body)

    with pytest.raises(CapabilityError):
        await post(order.model_copy(update={"ceiling": "0"}))
    with pytest.raises(CapabilityError):
        await post(order.model_copy(update={"basis": "0" * 64}))
    a, b = await asyncio.gather(post(order), post(order))
    assert a == b and a.state == "queued" and a.meter == "not_called"
    task = str(a.task_id)
    case["reads"] = []
    release_id = uuid4()

    async def read(req):
        case["reads"].append(req)
        assert req.order == order and req.task_id == a.task_id
        if case.get("revoked"):
            raise CapabilityError("Excerpt withdrawn")
        return Excerpt(receipt=release_id, text=LINE)

    case["read"] = read

    @asynccontextmanager
    async def host():
        async with db() as session:
            yield await engine(
                FormalMethods(WorkbenchRepository(session)), OWNER, read_excerpt=read
            )

    async with host() as api:
        info = await api.repo.get_task(task)
        assert not info["environment_id"] and not info["project_root"]
        assert LINE not in json.dumps(info["pack_snapshot"])
        _, job = await api.authority(OWNER, info, info["pack_source"])
        assert job["input"] == {"lines": [{"line": 2, "text": LINE}]}
    wire = leaf_responses_body(job, ROUTE.model, ROUTE.output_tokens)
    case["schema"] = wire["text"]["format"]["schema"]
    wire["input"] = wire["input"][1:]
    return host, task, cred, wire


async def run_setup(db, case, output):
    cipher = Fernet(Fernet.generate_key())
    s = await stack(db, setup_case=prepare, cipher=cipher, case=case, result=output)
    s.driver.credential_cipher = cipher
    s.driver.read_excerpt = case["read"]
    return s


async def recovered(db, case):
    from app.application.workbench.library_organization import receipt

    order = case["order"]
    async with db() as session:
        repo = WorkbenchRepository(session)
        found = await receipt(repo, order.operation_id)
        assert found == await receipt(repo, order.operation_id)
        assert found.approval == order.approval and found.revision == order.revision
        assert await session.scalar(text("SELECT count(*) FROM workbench_tasks")) == 1
        return found


@pytest.mark.parametrize("mode", ["ready", "revoked", "wrong_line"])
async def test_one_turn_only_for_live_lines(db, mode):
    case = {}
    output = (
        OUTPUT
        if mode != "wrong_line"
        else dict(items=[dict(OUTPUT["items"][0], line=1)], missing=[])
    )
    s = await run_setup(db, case, output)
    s.units.ready = True
    case["revoked"] = mode == "revoked"
    await drive(s)
    result = await recovered(db, case)
    assert result.state == ("ready" if mode == "ready" else "failed")
    assert bool(result.candidates) == (mode == "ready")
    assert result.meter == ("not_called" if mode == "revoked" else "measured")
    assert len(s.provider_requests) == (0 if mode == "revoked" else 1)
    if result.candidates:
        assert result.candidates.model_dump() == OUTPUT and len(case["reads"]) >= 4
        contract = jsonschema.Draft202012Validator(case["schema"])
        relation = dict(kind="relation", value="orbits", line=2, left="A", right="B")
        contract.validate(dict(items=[*OUTPUT["items"], relation], missing=[]))
        for wrong in (
            dict(relation, right=None),
            dict(relation, left=None),
            dict(relation, kind="summary"),
        ):
            assert not contract.is_valid(dict(items=[wrong], missing=[]))


@pytest.mark.skipif(
    os.getenv("RUN_CODEX_INSTRUCTION_PROBE") != "1",
    reason="requires the pinned isolated Codex image",
)
async def test_isolated_organization_codex(db, make_client, monkeypatch, tmp_path):
    from app.interfaces.http.internal import instruction_control

    case = {}
    s = await run_setup(db, case, None)
    monkeypatch.setattr(instruction_control, "read_excerpt", case["read"])
    await isolated_round(
        db,
        make_client.app,
        monkeypatch,
        tmp_path,
        s,
        None,
        False,
        1,
        provider_output=OUTPUT,
    )
    result = await recovered(db, case)
    assert (
        result.state == "ready"
        and result.meter == "measured"
        and result.tokens is not None
        and result.tokens["total"] > 0
    )
    assert result.candidates and result.candidates.model_dump() == OUTPUT


async def test_owner_follows_confirmed_bill_to_library_without_opening_private_session(
    db, make_client
):
    from test_usage_reporting_db import Receiver
    from test_workbench_ledger_db import OTHER

    from app.application.workbench.usage_reporting import deliver
    from app.infrastructure.workbench.usage_outbox import UsageQueue

    case = {}
    s = await run_setup(db, case, OUTPUT)
    s.units.ready = True
    await drive(s)
    turn = await recovered(db, case)
    assert turn.state == "ready" and turn.meter == "measured"
    path = f"/api/workbench/usage/{turn.attempt_id}"
    async with make_client(OWNER) as http:
        assert (await http.get(path)).status_code == 404
    queue, client = UsageQueue(db), Receiver()
    assert await deliver(queue, client)
    async with db() as session, session.begin():
        await session.execute(
            text("UPDATE workbench_usage_outbox SET next_check=now() WHERE ref=:ref"),
            {"ref": turn.attempt_id},
        )
    assert await deliver(queue, client)
    assert client.lookups == [False, True]
    async with make_client(OTHER) as http:
        assert (await http.get(path)).status_code == 404
    async with make_client(OWNER) as http:
        response = await http.get(path)
        assert response.status_code == 200, response.text
        assert "no-store" in response.headers["cache-control"]
        info = response.json()
        assert set(info) == {"kind", "operation", "receipt"}
        assert info["kind"] == "library-organize" and info["operation"] == str(
            turn.operation_id
        )
        assert info["receipt"]["reference"] == str(turn.attempt_id)
    assert turn.billing_reference is None
    assert (await recovered(db, case)).billing_reference == turn.attempt_id
    async with db() as session, session.begin():
        await session.execute(
            text(
                "UPDATE workbench_usage_outbox SET ack=jsonb_set(ack,'{amount}',to_jsonb('23.000000'::text)) WHERE ref=:ref"
            ),
            dict(ref=turn.attempt_id),
        )
    assert (await recovered(db, case)).billing_reference is None
    async with make_client(OWNER) as http:
        assert (await http.get(path)).status_code == 404
    assert len(s.provider_requests) == 1
