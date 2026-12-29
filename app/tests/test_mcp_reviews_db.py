"""Authorizations survive a restart only for their reviewed purpose, version and audience."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from mcp_review_fixture import dossier, file, review
from sqlalchemy import text
from test_capabilities_db import (
    OPERATION,
    OWNER,
    TOOLS,
    Remote,
    approval,
    body,
    selected_proofs,
    service,
)
from test_mcp_intake_db import actors, run
from test_public_operations_db import SPEC, publish
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from tool_invocation_support import request_call

from app.application.errors.exceptions import AppException
from app.domain.workbench.capabilities import CapabilityError, SelectionPut, tool_key
from app.domain.workbench.mcp_reviews import ReviewRequest
from app.domain.workbench.tool_operations import FormalExecutionCost
from app.domain.workbench.tool_registry import ToolRegistration
from app.infrastructure.workbench import mcp_decisions, mcp_deployments, mcp_rules
from app.infrastructure.workbench.repository import WorkbenchRepository

TOOL = dict(TOOLS[0], name="read_headers")
REG = ToolRegistration.discover("mcp", SPEC.url, TOOL)
READ = OPERATION.model_copy(
    update=dict(
        tool_name=TOOL["name"],
        operation=TOOL["name"],
        descriptor_digest=REG.descriptor_digest,
        effect="read",
        formal_execution_cost=FormalExecutionCost(
            incremental_cost="0",
            currency="CNY",
            evidence_reference="price-1",
            evidence_digest="sha256:" + "2" * 64,
        ),
    )
)


async def setup(db, monkeypatch):
    user, staff, other, ops, independent = await actors(db, monkeypatch)
    await publish(db, monkeypatch, [*TOOLS, TOOL])
    async with db.begin() as s:
        await s.execute(
            text(
                "UPDATE workbench_mcp_requests SET owner_actor_id=:user WHERE service_id=:id"
            ),
            dict(user=user.actor_id, id=SPEC.service_id),
        )
    from types import SimpleNamespace

    return (
        SimpleNamespace(workbench_mcp_services=(SPEC,), env=SPEC.environment),
        staff,
        other,
        ops,
        independent,
    )


def test_direct_needs_read_and_price():
    for op in (OPERATION, READ.model_copy(update={"formal_execution_cost": None})):
        with pytest.raises(ValueError, match="zero-cost read"):
            dossier(SPEC, [op], direct=True)


async def test_agent_direct_and_replacement_are_independent(db, monkeypatch):
    settings, staff, other, ops, independent = await setup(db, monkeypatch)
    original = dossier(SPEC, [READ], direct=True)
    await file(db, SPEC, original)

    async def page():
        return await run(
            db,
            mcp_deployments.reviewed_operations,
            staff,
            settings,
            SPEC.service_id,
            revision=1,
        )

    assert (await page())["approved_count"] == 0
    body1, receipt = await review(db, staff, settings, agent=False, direct=True)
    assert receipt.items[0].direct and not receipt.items[0].agent
    assert await run(db, mcp_decisions.recent, staff) == [receipt]
    assert await run(db, mcp_decisions.recent, other) == []
    assert await run(db, mcp_decisions.receipt, other, body1.operation_id) is None

    async def submit(staff, body, current=None):
        return await run(
            db,
            mcp_decisions.decide,
            staff,
            settings,
            SPEC.service_id,
            body,
            AsyncMock(return_value=current or staff),
        )

    assert await submit(staff, body1) == receipt
    with pytest.raises(AppException):
        await submit(ops, body1)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, operations=repo.default_catalog)
        await repo.personal_mcp_services(OWNER)
        pin = svc.operations.formal_policy(REG).policy_digest
        with pytest.raises(CapabilityError):
            svc.operations.require(REG)
        with pytest.raises(CapabilityError):
            svc.operations.formal_policy(REG, caller="model")
        with pytest.raises(CapabilityError):
            svc.operations.formal_policy(
                ToolRegistration.discover(
                    "mcp", SPEC.url, dict(TOOL, description="changed")
                )
            )
    after = await page()
    assert (after["agent_count"], after["direct_count"], after["approved_count"]) == (
        0,
        1,
        1,
    )
    proposal = next(
        row["proposal"] for row in after["items"] if row["name"] == TOOL["name"]
    )
    switch = body1.model_copy(
        update={
            "items": (
                body1.items[0].model_copy(
                    update=dict(agent=True, direct=False, previous=proposal.previous)
                ),
            )
        }
    )
    with pytest.raises(AppException) as err:
        await submit(staff, switch)
    assert err.value.code == "operation_mismatch"
    switch = switch.model_copy(update={"operation_id": uuid4()})
    with pytest.raises(AppException):
        await submit(staff, switch, ops)
    independent.return_value.result = "same"
    with pytest.raises(AppException):
        await submit(staff, switch)
    independent.return_value.result = "different"
    raced = await asyncio.gather(
        submit(staff, switch), submit(other, switch), return_exceptions=True
    )
    assert sum(isinstance(r, AppException) and r.status_code == 409 for r in raced) == 1
    async with db() as s:
        repo = WorkbenchRepository(s)
        await repo.personal_mcp_services(OWNER)
        assert repo.default_catalog.require(REG).policy_digest != pin
        with pytest.raises(CapabilityError):
            repo.default_catalog.formal_policy(REG)
        assert repo.default_catalog.formal_policy(REG, caller="model").agent_approved
    newer = dossier(SPEC, [READ])
    await file(db, SPEC, newer)
    assert (await page())["agent_count"] == 0
    async with db.begin() as s:
        assert not await mcp_rules.file_rules(s, SPEC, original)
        assert await mcp_rules.file_rules(s, SPEC, newer, check=True)
    assert await run(db, mcp_decisions.receipt, staff, body1.operation_id) == receipt
    assert (await page())["approved_count"] == 0
    with pytest.raises(AppException):
        await review(db, staff, settings, direct=True)


async def test_batch_fails_closed_for_changed_definition_and_expired_evidence(
    db, monkeypatch
):
    settings, staff, *_ = await setup(db, monkeypatch)
    batch = dossier(SPEC, [READ, OPERATION])
    await file(db, SPEC, batch)
    request = ReviewRequest(
        action="review_modes",
        operation_id=uuid4(),
        revision=1,
        basis=(
            await run(
                db,
                mcp_deployments.reviewed_operations,
                staff,
                settings,
                SPEC.service_id,
                revision=1,
            )
        )["listing"]["digest"],
        items=tuple(
            dict(agent=True, direct=False, rule_digest=rule.proof(SPEC), previous=None)
            for rule in batch.rules
        ),
    )
    changed = dossier(
        SPEC, [OPERATION.model_copy(update={"descriptor_digest": "b" * 64})]
    )
    await file(db, SPEC, changed)
    with pytest.raises(AppException):
        await run(
            db,
            mcp_decisions.decide,
            staff,
            settings,
            SPEC.service_id,
            request,
            AsyncMock(return_value=staff),
        )
    assert await run(db, mcp_decisions.receipt, staff, request.operation_id) is None
    async with db() as s:
        assert not await mcp_rules.admitted(s, {SPEC.service_id: SPEC})
    await review(db, staff, settings)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(UTC) + timedelta(days=1)

    monkeypatch.setattr(mcp_rules, "datetime", Later)
    async with db() as s:
        assert not await mcp_rules.admitted(s, {SPEC.service_id: SPEC})


async def test_revocation_between_request_and_dispatch_keeps_original_receipt(
    db, monkeypatch
):
    settings, staff, *_ = await setup(db, monkeypatch)
    await file(db, SPEC, dossier(SPEC, [OPERATION]))
    _, first = await review(db, staff, settings)
    _, _, sid = await seed(db)
    remote = Remote()
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote, operations=repo.default_catalog)
        account = await svc.library.create_connection(OWNER, body())
        key = tool_key(account["id"], "send")
        selection = await svc.choices.selection(OWNER, sid)
        await svc.choices.save_selection(
            OWNER,
            sid,
            SelectionPut(
                revision=selection["revision"],
                tool_proofs=selected_proofs(selection, key),
                purpose="Send once",
            ),
        )
        runtime = await svc.turns.prepare(OWNER, sid)
        token = runtime["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
            "Authorization"
        ].split()[1]
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote, operations=repo.default_catalog)
        result = await request_call(svc, sid, token, key, {"to": "reader@example.test"})
        call = await repo.capability_call(OWNER, result["call_id"])
    await review(db, staff, settings, agent=False)
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo, remote, operations=repo.default_catalog)
        try:
            result = await svc.actions.decide(OWNER, call["id"], approval(call))
        except CapabilityError:
            pass
        else:
            assert result["status"] != "succeeded"
        assert not remote.calls
    assert await run(db, mcp_decisions.receipt, staff, first.operation_id) == first


async def test_empty_rollback_and_approved_evidence_are_distinct(db, monkeypatch):
    from pathlib import Path
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError

    migration = run_path(
        str(
            Path(__file__).parents[1]
            / "alembic/versions/20261230_0169_mcp_operation_reviews.py"
        )
    )

    def apply(conn, *steps):
        with Operations.context(MigrationContext.configure(conn)):
            for step in steps:
                migration[step]()

    async with db.begin() as session:
        await (await session.connection()).run_sync(apply, "downgrade", "upgrade")
    settings, staff, *_ = await setup(db, monkeypatch)
    await file(db, SPEC, dossier(SPEC, [READ], direct=True))
    body, receipt = await review(db, staff, settings, agent=False, direct=True)
    with pytest.raises(DBAPIError, match="Retain MCP review evidence"):
        async with db.begin() as session:
            await (await session.connection()).run_sync(apply, "downgrade")
    assert await run(db, mcp_decisions.receipt, staff, body.operation_id) == receipt
