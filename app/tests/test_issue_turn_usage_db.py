"""The consented receipt and the owner's execution view must describe the same turn."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from test_issue_evidence_db import USER, action
from test_runtime_issues_db import OWNER, call, setup
from test_workbench_ledger_db import db as db
from test_workbench_ledger_db import seed
from turn_model_fixture import platform_turn

from app.application.dto.runtime_issue import Claim, OriginalReport, Reply
from app.application.workbench.execution_evidence import execution_evidence
from app.application.workbench.session_service import SessionService
from app.infrastructure.workbench import issue_evidence as evidence
from app.infrastructure.workbench import runtime_issues as desk
from app.infrastructure.workbench.repository import WorkbenchRepository


async def report_usage(db, monkeypatch, sample):
    staff, _, _, _ = await setup(db, monkeypatch)
    req = uuid4()
    _, _, sid = await seed(db, root="/home/u/research/other")
    async with db() as s:
        repo = WorkbenchRepository(s)

        async def report():
            payload = {
                "turnId": "same",
                "threadId": "target",
                "cost": {"call_tokens": {"total": 17}},
            }
            if sample == "wrong":
                payload["threadId"] = "previous"
            if sample == "missing":
                del payload["threadId"]
            if sample == "mixed":
                payload["turn"] = {"id": "same", "threadId": "previous"}
            if sample == "empty":
                del payload["cost"]
            if sample == "zero":
                payload["cost"]["call_tokens"]["total"] = 0
            await repo.append_event(
                session_id=sid,
                kind="usage",
                event_type="thread/tokenUsage/updated",
                payload=payload,
            )

        async with repo.transaction():
            await repo.set_session_thread(sid, "target")
            if sample == "before":
                await report()
        await platform_turn(SessionService(repo), sid, OWNER, "private", str(req))
        async with repo.transaction():
            await repo.acquire_leases(runner_id="receipt", ttl_seconds=30)
            cmd = next(
                c
                for c in await repo.claim_commands(claimed_by="receipt")
                if c["session_id"] == sid
            )
            await repo.require_dispatch(cmd, begin=True)
            if sample == "fast":
                await report()
            accepted = await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/accepted",
                payload={
                    "command_id": cmd["id"],
                    "request_id": str(req),
                    "by": "user",
                    "agent_dispatch": cmd["payload"]["agent_dispatch"],
                    "turn": {"id": "same"},
                    "thread_id": "target",
                },
            )
            if sample not in ("before", "fast"):
                await report()
        owner = await execution_evidence(repo, sid, str(accepted["id"]), OWNER)
    preview = await call(db, evidence.preview, USER, None, req)
    body = OriginalReport(
        category="receipt", snapshot=preview.snapshot, operation_id=uuid4()
    )
    receipt = await call(db, evidence.original_report, USER, None, req, body)
    key = receipt.issue_id
    await call(db, desk.assign, staff, key, Claim(operation_id=uuid4(), revision=1))
    view = await call(db, desk.inspect_issue, staff, key)
    assert not view.execution
    return owner, staff, key, view


@pytest.mark.parametrize(
    "sample", ["wrong", "mixed", "missing", "before", "empty", "fast", "zero", "normal"]
)
async def test_receipt_matches_the_owner_execution_view(db, monkeypatch, sample):
    owner, staff, key, view = await report_usage(db, monkeypatch, sample)
    await call(
        db, evidence.disposition, staff, key, action(view, "ask", piece="receipt")
    )
    progress = await call(db, evidence.progress, USER, key)
    await call(
        db,
        evidence.reply,
        USER,
        key,
        Reply(
            operation_id=uuid4(),
            revision=progress.revision,
            evidence_id=progress.pending,
            piece="receipt",
            message="see receipt",
        ),
    )
    final = await call(db, desk.inspect_issue, staff, key)
    tokens = 17 if sample in ("normal", "fast") else (0 if sample == "zero" else None)
    expected = "reported" if tokens is not None else "unknown"
    assert (
        owner.reported_tokens,
        view.facts["usage"],
        progress.preview["usage"],
        final.feedback[-1].fragment["usage"],
    ) == (tokens, expected, expected, expected)
    assert "target" not in final.facts.values()
    assert final.facts == view.facts
    async with db() as s:
        assert await s.scalar(text("select count(*) from workbench_calls")) == 0


async def test_unverified_legacy_usage_is_not_forwarded_or_reconstructed(
    db, monkeypatch
):
    _, staff, key, original = await report_usage(db, monkeypatch, "normal")
    await call(
        db, evidence.disposition, staff, key, action(original, "ask", piece="receipt")
    )
    progress = await call(db, evidence.progress, USER, key)
    assert progress.preview["usage"] == "reported"
    assert "usage_basis" not in original.facts and "usage_basis" not in progress.preview
    await call(
        db,
        evidence.reply,
        USER,
        key,
        Reply(
            operation_id=uuid4(),
            revision=progress.revision,
            evidence_id=progress.pending,
            piece="receipt",
            message="see receipt",
        ),
    )

    # Recreate the pre-upgrade snapshot and already delivered supplement. The
    # underlying observations still exist, but the snapshot never checked them.
    async with db() as s:
        async with s.begin():
            await s.execute(
                text("UPDATE runtime_issue SET facts=facts-'usage_basis' WHERE id=:id"),
                {"id": key},
            )
    historical = await call(db, desk.inspect_issue, staff, key)
    assert historical.facts["usage"] == "unknown"
    assert historical.feedback[-1].fragment["usage"] == "unknown"
    owner = await call(db, evidence.progress, USER, key)
    assert owner.feedback[-1].fragment["usage"] == "unknown"
    await call(
        db, evidence.disposition, staff, key, action(historical, "ask", piece="receipt")
    )
    again = await call(db, evidence.progress, USER, key)
    assert again.preview["usage"] == "unknown"
    async with db() as s:
        assert (
            await s.scalar(
                text("select facts->>'usage' from runtime_issue where id=:id"),
                {"id": key},
            )
            == "reported"
        )
        assert (
            await s.scalar(
                text(
                    "select fragment->>'usage' from runtime_issue_feedback where issue_id=:id and fragment is not null"
                ),
                {"id": key},
            )
            == "reported"
        )
