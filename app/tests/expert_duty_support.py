"""Exercise timer replay against the same ordinary expert that just delivered."""

import asyncio
import hashlib
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_workbench_ledger_db import OTHER, OWNER

from app.application.workbench.expert_duties import wake
from app.domain.workbench.errors import StaleStateVersion
from app.interfaces.http.web import workbench_expert as routes


async def verify_period(
    db, patch, client, path, result, reference, qualified=None, *, owner=OWNER
):
    class Area:
        live = True
        hold = False

        def __init__(self):
            self.writes = []
            self.pin = None

        async def write_output(self, **args):
            self.writes.append(args)
            if self.hold:
                started.set()
                await resume.wait()
            assert args["content"] == result["delivery"][output].encode()
            self.pin = self.pin or {
                "material_id": str(uuid4()),
                "version_no": 1,
                "sha256": hashlib.sha256(args["content"]).hexdigest(),
            }
            return {
                **self.pin,
                "provenance_basis": {
                    "task_window": {
                        "started_at": args["task_started_at"],
                        "finished_at": args["task_finished_at"],
                    }
                },
            }

        async def find_output(self, **args):
            assert args.pop("require_available")
            assert all(self.writes[0][key] == value for key, value in args.items())
            return self.pin if self.live else {}

    started, resume = asyncio.Event(), asyncio.Event()
    area = Area()
    patch.setattr(routes, "knowbase_v2", lambda: area)
    patch.setattr(
        routes,
        "get_settings",
        lambda: SimpleNamespace(workbench_output_write_enabled=True),
    )
    origin = path.rsplit("/", 1)[1]

    output = next(iter(result["delivery"]))
    body = {
        "instruction": "Please return a receipt",
        "interval_hours": 1,
        "match_budget": {"limit": "1.50", "currency": "CNY"},
        "output": output,
    }
    created = await client.put(path + "/duty", json=body)
    assert created.status_code == 200, created.text
    assert created.json()["config"]["reference"] == reference.model_dump(mode="json")
    period = datetime.fromisoformat(created.json()["next_at"])

    async def summary(view, state):
        from uuid import UUID

        from app.infrastructure.repositories.subscription_index import (
            read_subscriptions,
        )

        async with db() as session:
            pin = UUID(origin)
            other = OTHER if owner == OWNER else OWNER
            hidden = await read_subscriptions(session, UUID(str(other)), None, 1, pin)
            assert not hidden.items
            [item] = (
                await read_subscriptions(session, UUID(str(owner)), view, 5, pin)
            ).items
            assert (
                item.item_id == pin and item.state == state and item.kind == "project"
            )
            assert (item.next_at == period) == (state == "active")
            assert body["instruction"] not in item.model_dump_json()
            detail = await client.get(
                path + "/duty", params={"project": str(item.project_id)}
            )
            detail.raise_for_status()
            assert detail.json()["origin"] == origin
            assert detail.json()["state"] == state
            mismatch = await client.get(
                path + "/duty", params={"project": str(uuid4())}
            )
            assert mismatch.status_code == 404
            return item.revision

    before = await summary("attention", "awaiting_output")

    async def trigger(actor=owner):
        async with db() as session:
            svc = routes.find_expert_service(session)
            svc.now = lambda: period
            return await wake(svc, actor, origin, period, area)

    assert await trigger() is None
    wrong = await client.put(path + "/duty/output", json={"execution_id": str(uuid4())})
    assert wrong.status_code == 409 and not area.writes
    release = {"execution_id": result["execution"]["task_id"]}
    area.hold = True
    pending = asyncio.create_task(client.put(path + "/duty/output", json=release))
    try:
        async with asyncio.timeout(8):
            await started.wait()
            withdrawn = await client.put(path + "/duty/withdrawal", json=release)
            withdrawn.raise_for_status()
    finally:
        area.hold = False
        resume.set()
        superseded = await pending
    assert superseded.status_code == 409
    area.writes.clear()
    a, b = await asyncio.gather(
        *(client.put(path + "/duty/output", json=release) for _ in range(2))
    )
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    assert a.json() == b.json() and len(area.writes) == 1
    active = await summary("active", "active")
    assert active != before
    (await client.put(path + "/duty/state", json={"paused": True})).raise_for_status()
    assert (await summary("attention", "paused")) != active
    assert await trigger() is None
    # Simulate a migrated, already released duty without an owner-confirmed limit.
    from sqlalchemy import text

    async with db() as session, session.begin():
        await session.execute(
            text("""UPDATE workbench_expert_duties
          SET config=jsonb_set(config, '{match_budget}', 'null'::jsonb)
          WHERE origin=:id AND paused"""),
            {"id": origin},
        )
    pending_cap = (await client.get(path + "/duty")).json()
    assert pending_cap["config"]["match_budget"] is None
    assert (
        await client.put(path + "/duty/state", json={"paused": False})
    ).status_code == 409
    confirm = path + "/duty/budget"
    terms = {"match_budget": body["match_budget"], "revision": pending_cap["revision"]}
    assert (
        await client.put(
            confirm, json={**terms, "revision": created.json()["revision"]}
        )
    ).status_code == 409
    assert await trigger() is None
    accepted = await client.put(confirm, json=terms)
    assert accepted.status_code == 200, accepted.text
    assert (
        accepted.json()["paused"]
        and accepted.json()["approved"] == pending_cap["approved"]
    )
    assert (await client.put(confirm, json=terms)).json() == accepted.json()
    changed = {**terms, "match_budget": {"currency": "CNY", "limit": "3"}}
    assert (await client.put(confirm, json=changed)).status_code == 409
    assert await trigger() is None
    (await client.put(path + "/duty/state", json={"paused": False})).raise_for_status()
    (await client.put(path + "/duty/withdrawal", json=release)).raise_for_status()
    assert await trigger() is None
    (await client.put(path + "/duty/output", json=release)).raise_for_status()
    area.live = False
    with pytest.raises(StaleStateVersion):
        await trigger()
    area.live = True
    from app.domain.workbench.errors import NotFound

    with pytest.raises(NotFound):
        await trigger(OTHER if owner == OWNER else OWNER)
    if qualified is not None:
        qualified.remove(reference)
        with pytest.raises(StaleStateVersion):
            await trigger()
        qualified.add(reference)
    async with db() as session:
        repo = routes.find_expert_service(session).repo
        due = await repo.due_duties(period)
        assert [(str(row["origin"]), row["next_at"]) for row in due] == [
            (origin, period)
        ]
    records = await asyncio.gather(trigger(), trigger())
    assert sum(item is not None for item in records) == 1
    new = next(item for item in records if item)
    assert new["task_id"] != origin
    restored = (await client.get(path + "/duty")).json()
    assert restored["current_match"] == new["task_id"] and restored["approved"] is None
    opened = (await client.get("/api/workbench/find-expert/" + new["task_id"])).json()
    assert opened["followup"]["released"]["material"] == area.pin
    async with db() as session:
        repo = routes.find_expert_service(session).repo
        assert not await repo.due_duties(period)
        task = await repo.get_task(new["task_id"], owner_actor_id=owner)
        assert task["original_input"]["input"]["reference"] == reference.model_dump(
            mode="json"
        )
    assert await trigger() is None
