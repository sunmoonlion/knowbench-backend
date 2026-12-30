"""Exercise timer replay against the same ordinary expert that just delivered."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_workbench_ledger_db import OTHER, OWNER

from app.application.workbench.expert_duties import wake
from app.domain.workbench.errors import StaleStateVersion
from app.interfaces.http.web import workbench_expert as routes


async def verify_period(
    db,
    patch,
    client,
    path,
    result,
    reference,
    qualified=None,
    *,
    owner=OWNER,
    carry=True,
):
    class Area:
        lookups = 0

        async def write_output(self, **args):
            pytest.fail("Release must not save any personal file")

        async def find_output(self, **args):
            self.lookups += 1
            assert args["require_available"]
            return {}

    area = Area()
    settings = SimpleNamespace(
        workbench_duty_schedule_enabled=True, workbench_duty_release_enabled=True
    )
    patch.setattr(routes, "get_settings", lambda: settings)
    patch.setattr(routes, "knowbase_v2", lambda: area)
    origin = path.rsplit("/", 1)[1]

    output = next(iter(result["delivery"]))
    body = {
        "instruction": "Please return a receipt",
        "interval_hours": 1,
        "match_budget": {"limit": "1.50", "currency": "CNY"},
        "output": output if carry else None,
    }
    choices = result["duty_delivery"]["slots"][output]
    if carry and choices:
        body["value_slot"] = choices[0]
    invalid = await client.put(
        path + "/duty", json={**body, "value_slot": "never-declared"}
    )
    assert invalid.status_code == 409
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

    async def trigger(actor=owner, *, observed=None, offline=False):
        async with db() as session:
            svc = routes.find_expert_service(session)
            svc.now = lambda: period
            if offline:
                svc.formal_registry = None
            return await wake(
                svc, actor, origin, period, area, observed_revision=observed
            )

    if not carry:
        await summary("active", "active")
        settings.workbench_duty_release_enabled = False
        records = await asyncio.gather(trigger(), trigger())
        [made] = [item for item in records if item]
        opened = (
            await client.get("/api/workbench/find-expert/" + made["task_id"])
        ).json()
        assert "released" not in opened["followup"] and area.lookups == 0
        assert await trigger() is None
        return
    before = await summary("attention", "awaiting_output")
    assert await trigger() is None
    pin = result["duty_delivery"]
    release = {
        "execution_id": result["execution"]["task_id"],
        "revision": created.json()["revision"],
        "artifact": pin["artifact"],
        "version": pin["version"],
        "sha256": pin["sha256"],
        "output": output,
    }
    for changed in [
        {"execution_id": str(uuid4())},
        {"sha256": "0" * 64},
        {"output": "not-delivered"},
    ]:
        wrong = await client.put(path + "/duty/output", json={**release, **changed})
        assert wrong.status_code == 409
    settings.workbench_duty_release_enabled = False
    assert (await client.put(path + "/duty/output", json=release)).status_code == 409
    settings.workbench_duty_release_enabled = True
    a, b = await asyncio.gather(
        *(client.put(path + "/duty/output", json=release) for _ in range(2))
    )
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    assert a.json() == b.json() and "material" not in a.json()["approved"]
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

    async def revision():
        return (await client.get(path + "/duty")).json()["revision"]

    settings.workbench_duty_release_enabled = False
    withdrawn = await client.put(
        path + "/duty/withdrawal",
        json={"execution_id": release["execution_id"], "revision": await revision()},
    )
    withdrawn.raise_for_status()
    assert await trigger() is None
    settings.workbench_duty_release_enabled = True
    assert (await client.put(path + "/duty/output", json=release)).status_code == 409
    release["revision"] = await revision()
    grant = await client.put(path + "/duty/output", json=release)
    grant.raise_for_status()
    settings.workbench_duty_release_enabled = False
    snapshot = grant.json()["approved"]
    # A legacy material must still be live. A matching private copy is insufficient.
    async with db() as session:
        repo = routes.find_expert_service(session).repo
        async with repo.transaction():
            await repo.approve_duty_output(
                origin, {**snapshot, "material": {"material_id": str(uuid4())}}
            )
    with pytest.raises(StaleStateVersion):
        await trigger()
    assert area.lookups == 1
    async with db() as session:
        repo = routes.find_expert_service(session).repo
        async with repo.transaction():
            await repo.approve_duty_output(origin, snapshot)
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
    assert await trigger(observed="superseded") is None
    records = await asyncio.gather(trigger(), trigger())
    assert sum(item is not None for item in records) == 1
    new = next(item for item in records if item)
    assert new["task_id"] != origin
    restored = (await client.get(path + "/duty")).json()
    assert restored["current_match"] == new["task_id"] and restored["approved"] is None
    opened = (await client.get("/api/workbench/find-expert/" + new["task_id"])).json()
    assert opened["followup"]["released"] == snapshot and area.lookups == 1
    assert opened["followup"]["config_revision"] == 2
    assert opened["followup"]["period"] == period.isoformat()
    async with db() as session:
        repo = routes.find_expert_service(session).repo
        assert not await repo.due_duties(period)
        task = await repo.get_task(new["task_id"], owner_actor_id=owner)
        assert task["original_input"]["input"]["reference"] == reference.model_dump(
            mode="json"
        )
    assert await trigger() is None

    # Emulate an accepted dispatch whose schedule acknowledgement was lost.
    # A new revision must not duplicate that dispatch even with the registry offline.
    async with db() as session, session.begin():
        await session.execute(
            text("""UPDATE workbench_expert_duties
             SET current_match=origin, next_at=:due, approved=CAST(:prior AS jsonb),
             config_revision=config_revision+1 WHERE origin=:id"""),
            {"id": origin, "due": period, "prior": json.dumps(snapshot)},
        )
    assert await trigger(offline=True) == new
    after = (await client.get(path + "/duty")).json()
    assert after["current_match"] == new["task_id"]
    assert after["next_at"] == restored["next_at"]
    assert after["config_revision"] == 3 and after["approved"] is None
    assert await trigger(offline=True) is None

    assert after["outstanding_input"] == snapshot
    from app.application.workbench.expert_duties import released_value

    async def load_input():
        async with db() as session:
            return await released_value(
                routes.find_expert_service(session).repo,
                owner,
                origin,
                period.isoformat(),
                snapshot,
            )

    assert await load_input() == result["delivery"][output]
    withdrawal = await client.put(
        path + "/duty/withdrawal",
        json={"execution_id": snapshot["execution"], "revision": after["revision"]},
    )
    assert withdrawal.status_code == 200 and not withdrawal.json()["outstanding_input"]
    with pytest.raises(StaleStateVersion):
        await load_input()
    assert (await client.get(path + "/duty")).json()["current_match"] == new["task_id"]
