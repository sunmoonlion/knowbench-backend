"""The importer asks for one explicitly scoped inference and records only adopted needs."""

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from model_connection_fixture import disable_model, register_model
from skill_import_fixture import BASE
from sqlalchemy import text
from test_instruction_requests_db import ROUTE
from test_instruction_runner_db import drive, stack
from test_program_assistance_db import browser
from test_service_answers_db import engine
from test_workbench_ledger_db import OTHER, OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.formal_methods import FormalMethods
from app.domain.workbench.instruction_requests import leaf_responses_body
from app.domain.workbench.skill_suggestions import SuggestionTurn
from app.infrastructure.workbench.repository import WorkbenchRepository

RECEIPTS = BASE + "/suggestions/receipts"
LINE = "核对退货单时从签收邮件查回执。"
CONTENT = "private above\n" + LINE + "\nprivate below"
PROPOSAL = dict(line=2, resource="邮件查询", purpose="核对实际签收日期")


async def setup(db, *, cipher, case):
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

    async with browser(db) as client:
        created = await client.post(
            BASE,
            json=dict(
                preview_id=case["preview"], source=dict(kind="written", content=CONTENT)
            ),
        )
        assert created.status_code == 200, created.text
        (item,) = created.json()["candidates"]
        url = case["url"]
        target = dict(
            path=item["path"], digest=item["digest"], first_line=2, last_line=2
        )
        case["target"] = target
        assert (
            await client.get(RECEIPTS, params={"preview_id": case["preview"]})
        ).json() is None
        review = await client.post(url + "/review", json=target)
        assert review.status_code == 200, review.text
        offer = review.json()
        assert offer["material"] == {"2": LINE}
        assert offer["role"] == "executor" and offer["payer"] == "personal_external"
        assert not (
            await client.get(RECEIPTS, params={"preview_id": case["preview"]})
        ).json()
        body = dict(**target, basis=offer["basis"], operation_id=str(uuid4()))
        assert (await client.post(url, json=body | {"last_line": 3})).status_code == 409
        assert (
            await client.post(url, json=body | {"account_id": "personal"})
        ).status_code == 422
        results = await asyncio.gather(
            client.post(url, json=body), client.post(url, json=body)
        )
        for r in results:
            assert r.status_code == 200, r.text
        saved = results[0].json()
        assert results[1].json() == saved and saved["meter"] == "not_called"
        assert (await client.post(url, json=body | {"last_line": 3})).status_code == 409
        assert (
            await client.post(url, json=body | {"operation_id": str(uuid4())})
        ).status_code == 409
        assert (await client.post(url + "/review", json=target)).json() == saved
        case["approval"] = body
        task = saved["task_id"]
    async with host() as svc:
        info = await svc.repo.get_task(task)
        snap = SuggestionTurn.load(info)
        quote, job = await svc.authority(OWNER, info, snap.origin)
        assert quote["caller"] == snap.origin
        assert job["input"] == {"lines": [{"line": 2, "text": LINE}]}
        assert "private" not in json.dumps(job) and LINE not in json.dumps(
            info["pack_snapshot"], ensure_ascii=False
        )
    wire = leaf_responses_body(job, ROUTE.model, ROUTE.output_tokens)
    wire["input"] = wire["input"][1:]
    return host, task, cred, wire


@pytest.mark.parametrize(
    "mode", ["adopt", "program", "ignore", "late", "cancel", "revoked", "bad_source"]
)
async def test_suggestion_from_review_to_confirmation(db, mode):
    cipher = Fernet(Fernet.generate_key())
    preview = str(uuid4())
    url = f"{BASE}/{preview}/suggestions"
    case: dict[str, Any] = dict(preview=preview, url=url)
    returned = PROPOSAL | ({"line": 3} if mode == "bad_source" else {})
    s = await stack(
        db,
        setup_case=setup,
        cipher=cipher,
        case=case,
        result={"suggestions": [returned]},
    )
    s.driver.credential_cipher = cipher
    s.units.ready = True

    async def cancel():
        async with browser(db) as client:
            assert (await client.delete(f"{BASE}/{preview}")).status_code == 204

    if mode == "late":
        s.units.after_claim = cancel
    elif mode == "cancel":
        await cancel()
    elif mode == "revoked":
        async with s.host() as svc, svc.repo.transaction():
            await disable_model(svc.repo, OWNER, s.cred["id"])
    await drive(s)
    op = case["approval"]["operation_id"]
    async with browser(db, OTHER) as client:
        assert (await client.get(RECEIPTS, params={"operation": op})).status_code == 404
    async with browser(db) as client:
        r = await client.get(RECEIPTS, params={"operation": op})
        assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
        receipt = r.json()
        assert (await client.get(RECEIPTS)).json() == receipt
        assert (await client.get(RECEIPTS, params={"before": op})).json() is None
        assert (
            await client.get(RECEIPTS, params={"preview_id": case["preview"]})
        ).json() == receipt
        assert (await client.post(url, json=case["approval"])).json() == receipt
        async with db.begin() as session:
            for table in ["workbench_capability_assets", "workbench_calls"]:
                assert not await session.scalar(
                    text("SELECT count(*) FROM " + table)
                ), table
            assert not await session.scalar(
                text("""SELECT count(*) FROM workbench_capability_selections
                WHERE revision<>0 OR coalesce(jsonb_array_length(detail->'tools'),0)>0
                OR coalesce(jsonb_array_length(detail->'formal_methods'),0)>0""")
            )
            assert (
                await session.scalar(
                    text(
                        "SELECT count(*) FROM workbench_tasks WHERE pack_source='skill-suggest'"
                    )
                )
                == 1
            )
        if mode in ("cancel", "revoked"):
            assert not s.provider_requests and receipt["meter"] == "not_called"
            assert not receipt["proof"] and receipt["state"] == "failed"
            return
        assert (
            len(s.provider_requests) == 1
            and receipt["meter"] == "measured"
            and receipt["estimated"]
        )
        assert "private above" not in json.dumps(s.provider_requests)
        if mode in ("bad_source", "late"):
            assert not receipt["suggestions"] and not receipt["proof"]
            if mode == "late":
                assert not receipt["current"]
            else:
                assert receipt["state"] == "failed"
            return
        assert receipt["state"] == "ready" and receipt["current"]
        assert receipt["suggestions"] == [dict(**PROPOSAL, quote=LINE)]
        adopt = dict(operation_id=op, proof=receipt["proof"], index=0, requirement=0)
        need = dict(
            url="https://mail.example.test/mcp",
            name="find_receipt",
            purpose=PROPOSAL["purpose"],
        )
        target = case["target"]
        install = dict(
            operation_id=str(uuid4()),
            kind="written",
            path=target["path"],
            digest=target["digest"],
            name="多仓签收",
            description="核对退货",
            version="1",
            tool_requirements=[need],
            adoptions=[adopt],
        )
        path = f"{BASE}/{preview}/confirm"
        for patch in (
            dict(adoptions=[adopt | {"proof": "0" * 64}]),
            dict(tool_requirements=[need | {"purpose": "用户已填写"}]),
        ):
            assert (await client.post(path, json=install | patch)).status_code == 409
        field = "tool_requirements"
        if mode == "program":
            from test_skill_programs_db import register, use

            pin = await register(db)
            field = "program_requirements"
            adopt.pop("requirement")
            adopt["program"] = 0
            install.update(
                tool_requirements=[],
                program_requirements=[use(pin, purpose=PROPOSAL["purpose"])],
            )
            for bad in (
                {"adoptions": [adopt | {"requirement": 0}]},
                {"adoptions": [adopt, adopt]},
                {"adoptions": [adopt | {"program": 1}]},
            ):
                assert (await client.post(path, json=install | bad)).status_code == 422
            assert (
                await client.post(path, json=install | {field: [use(pin)]})
            ).status_code == 409
        if mode == "ignore":
            install.update(tool_requirements=[], adoptions=[])
        saved = await client.post(path, json=install)
        assert saved.status_code == 201, saved.text
        items = saved.json()["detail"][field]
        if mode == "ignore":
            assert not items
        else:
            [item] = items
            assert item["origin"] == "confirmed" and not item.get("connection_id")
            assert item["suggestion"] == dict(
                operation_id=op,
                index=0,
                proof=adopt["proof"],
                line=2,
                resource=PROPOSAL["resource"],
                quote=LINE,
            )
        assert (await client.post(path, json=install)).json() == saved.json()
        after = (
            await client.get(RECEIPTS, params={"preview_id": case["preview"]})
        ).json()
        assert (
            not after["current"]
            and not after["suggestions"]
            and after["estimated"] == receipt["estimated"]
        )
