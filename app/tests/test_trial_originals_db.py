"""Owner-staged originals belong to one exact program approval."""

import asyncio
import os
from base64 import b64decode
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_capabilities_db import service
from test_formal_method_use_routes_db import application
from test_formal_script_execution_db import RecordedExecutor, collect_script
from test_fulfillment_example import ROOT, expectation, program
from test_program_inbox_db import RAW, file_operations, listings
from test_program_trials_db import PATH, review
from test_registry_source_tasks_db import setup
from test_workbench_ledger_db import db as db

from app.application.workbench import program_inbox as inbox
from app.application.workbench.source_tasks import drive_script
from app.infrastructure.workbench.repository import WorkbenchRepository


@asynccontextmanager
async def staged(db, monkeypatch, *, files=None, desktop=None, **options):
    _, req, script, executor = await setup(db, "script", **options)
    async with listings(
        db, monkeypatch, files or [("shipments.csv", RAW)], desktop=desktop
    ) as (
        svc,
        source,
        claims,
    ):
        originals = [
            await inbox.decide(svc, *args, confirm) for args, confirm in claims
        ]
        pins = [r.pin() for r in sorted(originals, key=lambda r: r.target.call_id)]

        def factory(repo):
            obj = service(repo, operations=file_operations(desktop))
            obj.script_executor = executor
            obj.operations.script_tariff = script(repo).operations.script_tariff
            obj.browser_executor = source
            return obj

        async with AsyncClient(
            transport=ASGITransport(application(db, factory)),
            base_url="http://testserver",
        ) as web:
            available = await web.get(PATH + "/originals")
            assert available.status_code == 200, available.text
            assert available.json() == {
                "items": [pin.model_dump(mode="json") for pin in pins],
                "after": None,
            }
            sample = dict(
                req.model_dump(mode="json"),
                originals=[pin.reference().model_dump(mode="json") for pin in pins],
            )
            yield web, sample, factory, executor, source
        assert source.sent == len(claims)
        assert source.local_sent == int(bool(desktop))


async def test_original_is_bound_once_and_only_verified_receipts_survive(
    db, monkeypatch
):
    async with staged(db, monkeypatch) as (web, sample, factory, executor, source):
        review1 = await review(web, sample)
        review2 = await review(web, dict(sample, trial_id=str(uuid4())))
        assert (
            await web.post(PATH, json=dict(review1, originals=[]))
        ).status_code == 409
        responses = await asyncio.gather(
            *(web.post(PATH, json=data) for data in (review1, review2))
        )
        assert sorted(r.status_code for r in responses) == [200, 409]
        win = next(i for i, r in enumerate(responses) if r.status_code == 200)
        row = responses[win].json()
        body = [review1, review2][win]
        assert row["originals"][0]["program_received_at"] is None
        assert not (await web.get(PATH + "/originals")).json()["items"]
        assert (await web.post(PATH, json=dict(body, originals=[]))).status_code == 409
        sent = []
        start = executor.start

        async def check(owner, run, body):
            sent.append(body["inputs"])
            await start(owner, run, body)

        executor.start = check
        tid = row["task_id"]
        async with db() as session:
            svc = factory(WorkbenchRepository(session))
            await drive_script(svc, tid)
            assert len(sent) == 1
            assert [f["path"] for f in sent[0]] == ["arguments.json", "shipments.csv"]
            assert b64decode(sent[0][1]["data_base64"]) == RAW
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
        after = await web.post(PATH, json=body)
        assert after.status_code == 200, after.text
        result = after.json()
        assert result["state"] == "succeeded", result
        assert (
            result["originals"][0]["program_received_at"]
            and result["originals"][0]["cleared_at"]
        )
        assert len(result["received_inputs"]) == 2
        assert "data_base64" not in after.text
        assert len(sent) == 1
        async with db() as session:
            assert (
                await session.execute(
                    text("select sealed from workbench_program_inbox")
                )
            ).scalar_one() is None


BATCH = [(path.name, path.read_bytes()) for path in sorted(ROOT.glob("*.csv"))]
PACKS = [
    (name, (ROOT / "packs" / name).read_bytes() if name == "inventory.csv" else raw)
    for name, raw in BATCH
]


@pytest.mark.parametrize("case", ["missing", "replaced", "revoked", "swapped"])
async def test_each_original_is_attested_separately(db, monkeypatch, case):
    async with staged(db, monkeypatch, files=BATCH) as (
        web,
        sample,
        factory,
        executor,
        source,
    ):
        assert len(sample["originals"]) == 4
        quote = await review(web, sample)
        row = (await web.post(PATH, json=quote)).json()
        tid = row["task_id"]
        if case == "swapped":
            async with db.begin() as s:
                await s.execute(
                    text(
                        "update workbench_program_inbox set sealed=(select sealed from workbench_program_inbox order by call_id limit 1)"
                    )
                )
        if case == "revoked":

            async def revoke(owner, run, body):
                async with db.begin() as s:
                    await s.execute(
                        text(
                            "update workbench_capability_assets set revision=revision+1"
                        )
                    )

            executor.prepare = revoke
        async with db() as session:
            svc = factory(WorkbenchRepository(session))
            await drive_script(svc, tid)
            if case in ("swapped", "revoked"):
                assert not executor.calls
                return
            [run] = executor.calls
            evidence = executor.receipts[run]["result"]["received_inputs"]
            assert len(evidence) == 5
            missing = evidence[-1]["name"]
            if case == "missing":
                evidence.pop()
            else:
                evidence[-1]["sha256"] = "0" * 64
            await svc.delivery.reconcile_scripts()
            await drive_script(svc, tid)
        result = (await web.post(PATH, json=quote)).json()
        assert result["state"] == "failed" and result["failure"] == "delivery"
        assert not result["actual"] and not result["received_inputs"]
        assert len(result["originals"]) == 4
        for item in result["originals"]:
            assert item["cleared_at"]
            assert bool(item["program_received_at"]) == (
                item["target"]["file"]["name"] != missing
            )
        assert len(executor.calls) == 1


@pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_PROVISIONER_URL"),
    reason="requires local isolated provisioner",
)
@pytest.mark.parametrize(
    ("desktop", "problem"),
    [
        (None, None),
        (None, "period"),
        ("shipments", None),
        ("shipments", "period"),
        ("each-v1", None),
        ("packs-v2", None),
        ("packs-v2", "basis"),
        ("packs-v2", "other_layout"),
    ],
)
async def test_multi_warehouse_trial_reads_four_separate_originals(
    db, monkeypatch, desktop, problem
):
    draft = program()
    packs = desktop == "packs-v2"
    params = dict(
        source_mode="originals",
        stock_format="packs-v2" if packs else "each-v1",
        batch="DEMO-12",
        as_of="2026-12-20",
    )
    # A correct transport digest cannot establish the business meaning of the rows.
    exports = dict(PACKS if packs else BATCH)
    if problem == "period":
        exports["shipments.csv"] = exports["shipments.csv"].replace(
            b"2026-12-20", b"2026-12-19", 1
        )
    elif problem == "basis":
        exports["inventory.csv"] = exports["inventory.csv"].replace(
            b"net-after-reserve", b"includes-reserved"
        )
    elif problem == "other_layout":
        exports["inventory.csv"] = dict(BATCH)["inventory.csv"]
    async with staged(
        db,
        monkeypatch,
        files=list(exports.items()),
        desktop=desktop,
        script=draft.content,
        contract=draft.program_contract,
        arguments=params,
        executor=RecordedExecutor(),
    ) as (web, sample, factory, executor, source):
        expected = expectation(packs=packs)
        body = await review(web, dict(sample, expected=expected))
        approval = await web.post(PATH, json=body)
        assert approval.status_code == 200, approval.text
        row = approval.json()
        tid = row["task_id"]
        async with db() as session:
            await drive_script(factory(WorkbenchRepository(session)), tid)
        await collect_script(db, factory)
        async with db() as session:
            await drive_script(factory(WorkbenchRepository(session)), tid)
        result = (
            await web.get(PATH, params=dict(row["source"], trial_id=row["trial_id"]))
        ).json()
        assert result["arguments"] == params
        assert result["requested_python"] == "3.13"
        version = result["verified_environment"]["version"]
        assert version.startswith("3.13.") and version.split(".")[-1].isdigit()
        assert set(result["verified_environment"]) == {"version", "fingerprint"}
        if problem:
            assert result["state"] == "failed" and result["failure"] == "exit"
            assert result["comparison"] == "unavailable" and result["actual"] is None
            assert result["exit_code"] and result["exit_code"] != 0
        else:
            assert result["state"] == "succeeded" and result["comparison"] == "matched"
            assert result["actual"] == expected
        assert {f["name"] for f in result["received_inputs"]} == {
            "arguments.json",
            *(name for name, _ in BATCH),
        }
        originals = result["originals"]
        assert len(originals) == 4
        # One result attests and clears all four originals in a single update.
        received = originals[0]["program_received_at"]
        assert received and all(
            item["program_received_at"] == item["cleared_at"] == received
            for item in originals
        )
        assert result["amount"] and result["seconds"]
        local = [i["target"] for i in result["originals"] if "device_id" in i["target"]]
        if desktop:
            [item] = local
            target = {
                "shipments": ("shipments.csv", "Delivery.exe", "1.2.3"),
                "each-v1": ("inventory.csv", "Warehouse.exe", "1.2"),
                "packs-v2": ("inventory.csv", "Depot.exe", "2.0"),
            }[desktop]
            assert (
                item["file"]["name"],
                item["source"],
                item["application_version"],
            ) == target
            assert item["key"] == "DEMO-12"
            assert item["account"] == "Reader " + desktop
        else:
            assert not local
        assert len(executor.calls) == 1


@pytest.mark.parametrize("case", ["name", "large", "wrong_owner", "expired"])
async def test_review_fails_before_task_creation(db, monkeypatch, case):
    files = [("A.csv", RAW)]
    if case == "name":
        files.append(("a.csv", RAW))
    if case == "large":
        files = [(f"part{i}.csv", b"x" * (512 * 1024)) for i in range(4)]
    async with staged(db, monkeypatch, files=files) as (
        web,
        sample,
        factory,
        executor,
        source,
    ):
        if case == "expired":
            async with db.begin() as s:
                await s.execute(
                    text(
                        "update workbench_program_inbox set expires_at=clock_timestamp()-interval '1 second'"
                    )
                )
        if case == "wrong_owner":
            async with db.begin() as s:
                await s.execute(
                    text(
                        "update workbench_program_inbox set owner_actor_id=gen_random_uuid()"
                    )
                )
        if case in ("expired", "wrong_owner"):
            assert not (await web.get(PATH + "/originals")).json()["items"]
        response = await web.post(PATH + "/review", json=sample)
        assert 400 <= response.status_code < 500
        assert not executor.calls
        async with db() as session:
            assert not (
                await session.scalar(
                    text(
                        "select count(*) from workbench_tasks where pack_source='program-trial'"
                    )
                )
            )
