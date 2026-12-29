"""Child output versions, owner isolation and late operation receipts."""

import asyncio
import json

import pytest
from formal_plan_support import advance
from formal_recursive_support import setup_recursive
from test_formal_execution_db import approve
from test_workbench_ledger_db import OTHER
from test_workbench_ledger_db import db as db

from app.application.workbench.delegation_receipts import handoffs
from app.application.workbench.ledger import Ledger
from app.domain.workbench.errors import NotFound
from app.infrastructure.workbench.repository import WorkbenchRepository


@pytest.mark.parametrize("cancel", [True, False])
async def test_nested_receipts_are_read_only_and_include_late_results(db, cancel):
    ctx = await setup_recursive(db)
    pending = await advance(db, ctx)
    tid = pending["cases"][0]["task_id"]

    async def view(owner=ctx.owner):
        async with db() as s:
            return (await handoffs(WorkbenchRepository(s), owner, tid))["parents"]

    with pytest.raises(NotFound):
        await view(owner=OTHER)
    issued = await view()
    assert issued and all("can_close" not in p for p in issued)
    started = asyncio.Event()
    release = asyncio.Event()
    if cancel:
        original = ctx.remote.call

        async def delayed(*args):
            started.set()
            await release.wait()
            return await original(*args)

        ctx.remote.call = delayed
        action = asyncio.create_task(approve(db, ctx.request, ctx.factory, pending))
        try:
            await asyncio.wait_for(started.wait(), 10)
            async with db() as session:
                await Ledger(WorkbenchRepository(session)).request_cancel(
                    tid, control="runtime", owner_actor_id=ctx.owner
                )
            before = await view()
            assert any(group["missing"] for group in before)
        finally:
            release.set()
            await action
        records = await view()
        r = next(
            r for p in records for c in p["children"] for r in c["rounds"] if r["late"]
        )
        assert r["late"][0]["status"] == "succeeded"
        assert r["receipts"][-1]["state"] == "CANCELLED"
        assert len(ctx.remote.calls) == 1
    else:
        for _ in range(4):
            await approve(db, ctx.request, ctx.factory, pending)
            pending = await advance(db, ctx)
        assert pending["status"] == "passed"
    groups = await view()
    assert len(groups) == (2 if cancel else 3)
    assert groups == await view()
    seen = json.dumps(groups)
    for private in (
        "outputs",
        "workspace_path",
        "inputs",
        "executor_token",
        "gateway",
        "failure",
        "command",
        "next_owner",
    ):
        assert f'"{private}"' not in seen
    if cancel:
        return
    versions = [
        ref
        for group in groups
        for child in group["children"]
        for round_ in child["rounds"]
        for row in round_["receipts"]
        for ref in row["artifacts"]
    ]
    assert versions and all(set(v) == {"id", "version", "digest"} for v in versions)
    ref = versions[0]
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            original = next(
                a for a in await repo.list_artifacts(tid) if str(a["id"]) == ref["id"]
            )
            newer = await repo.put_artifact(
                task_id=tid,
                attempt_id=None,
                name=original["name"],
                kind=original["kind"],
                content={"private": "newer-output"},
                workspace_path="/private/hidden",
            )
            assert newer["version"] > ref["version"]
    assert groups == await view()
    assert newer["id"] not in seen
    assert "/private/hidden" not in seen
    assert len(ctx.remote.calls) == 4

    # A genuine assignment injected below the wrong parent is not a receipt
    # for that parent. Leave the original evidence intact.
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            events = await repo.list_task_events(
                tid, types=("method/delegationAssigned",)
            )
            event = events[0]
            request = event["payload"]
            wrong = next(
                p["parent_call_id"]
                for p in groups
                if p["parent_call_id"] != request["parent_call_id"]
            )
            await repo.append_event(
                session_id=str(event["session_id"]),
                task_id=tid,
                kind="task",
                event_type=event["type"],
                payload={**request, "parent_call_id": wrong},
            )
    assert groups == await view()


def test_meter_only_updates_its_own_child_even_after_business_closure():
    from decimal import Decimal

    from app.application.workbench.delegation_receipts import _charges

    def entry(aid, call, kind, amount):
        return {
            "attempt_id": aid,
            "script_call_id": call,
            "entry": kind,
            "amount": Decimal(amount),
        }

    model = {"id": "model", "refs": {"usage_pending": {"reserved": "6"}}}
    held = [
        entry("script", "first", "reserve", "6"),
        entry("script", "next", "reserve", "8"),
        entry("script", "first", "consume", "2"),
        entry("sibling", None, "consume", "3"),
    ]
    assert _charges(held, [model]) == {
        "script": (None, True),
        "model": (None, True),
        "sibling": ("3", False),
    }
    final = [
        *held,
        entry("script", "next", "consume", "4"),
        entry("model", None, "consume", "5"),
    ]
    assert _charges(final, []) == {
        "script": ("6", False),
        "model": ("5", False),
        "sibling": ("3", False),
    }
