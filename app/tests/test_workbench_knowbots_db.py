"""Old market URLs and profile references never create an executable task."""

import pytest
from knowbot_fixtures import KNOWBOT
from sqlalchemy import text
from test_workbench_ledger_db import OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_project_routes import machine, project
from test_workbench_routes import A, B
from test_workbench_routes import make_client as make_client

from app.application.workbench.ledger import Ledger
from app.domain.workbench.errors import NoSuchExpert
from app.infrastructure.workbench.repository import WorkbenchRepository

PROFILE = f"knowbot:{KNOWBOT}@1"


async def assert_no_work(db):
    async with db() as session:
        for table in (
            "tasks",
            "budget_ledger",
            "commands",
            "task_data",
            "calls",
            "attempts",
        ):
            assert (
                await session.scalar(text(f"select count(*) from workbench_{table}"))
                == 0
            )


async def test_retired_personal_list_and_direct_delegation_never_start_work(
    make_client, db
):
    async with make_client(A) as http:
        pid = (await project(http, await machine(http))).json()["id"]
    base = "/api/workbench"
    for actor in (A, B, A):
        async with make_client(actor) as http:
            for path in (
                "packs",
                "packs/FIN_REVIEW",
                f"packs/{PROFILE}",
                f"packs/{PROFILE}/data-needs",
            ):
                assert (await http.get(f"{base}/{path}")).status_code == 404
            assert (await http.delete(f"{base}/packs/{PROFILE}")).status_code == 404
            assert (
                await http.post(
                    f"{base}/knowbots/pin", json={"knowbot": f"{KNOWBOT}@1"}
                )
            ).status_code == 404
            for expert in (PROFILE, "FIN_REVIEW", "SMOKE", "NOPE"):
                body = {
                    "expert": expert,
                    "question": "查看报告",
                    "idempotency_key": "repeat-this",
                    "budget_limit": "2",
                }
                for extra in (
                    {},
                    {"question": "另一个问题"},
                    {"project_root": "/etc"},
                    {"budget_limit": "0"},
                ):
                    assert (
                        await http.post(
                            f"{base}/projects/{pid}/delegations", json=body | extra
                        )
                    ).status_code == 404
            assert (await http.get(f"{base}/sessions")).json()["sessions"] == []
            await assert_no_work(db)


async def test_internal_ledger_rejects_market_profile_without_a_task(db):
    _, _, sid = await seed(db, kind="expert")
    request = handover(sid).model_copy(update={"profile_id": PROFILE})
    for _ in range(2):
        async with db() as s:
            with pytest.raises(NoSuchExpert):
                await Ledger(WorkbenchRepository(s)).handover(
                    request, owner_actor_id=OWNER
                )
        await assert_no_work(db)
