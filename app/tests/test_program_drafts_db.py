"""Private draft revision, enrollment and deletion share the program locks."""

import asyncio
from typing import Literal
from uuid import uuid4

import pytest
from program_control_fixture import command_for, empty_workshop
from program_draft_fixture import fields
from pydantic import ValidationError
from sqlalchemy import text
from test_capabilities_db import service
from test_program_environment_requests_db import draft
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench import program_controls as controls
from app.application.workbench import program_drafts as editor
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.program_drafts import DraftDecision, DraftEdit, ProgramFields
from app.infrastructure.workbench.repository import WorkbenchRepository


def edit(revision=0, origin=None, **changes):
    data = fields(draft("3.13"))
    return DraftEdit(
        revision=revision, origin=origin, fields=ProgramFields(**{**data, **changes})
    )


def decision(row, action: Literal["register", "discard"] = "register"):
    return DraftDecision(
        revision=row.revision, stamp=row.stamp, action=action, operation_id=uuid4()
    )


async def test_concurrent_new_versions_require_explicit_comparison(db):
    source = uuid4()
    form = draft("3.13")
    pin = ProgramTarget(source_id=source, version=1, digest=form.content_digest())
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, source, 1, form)
        removal = await command_for(repo, OWNER, pin, "delete")
        copies = [
            await editor.write(repo, OWNER, uuid4(), edit(origin=pin, name=name))
            for name in ("One", "Two")
        ]
        assert (
            "drafts"
            in (
                await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
            ).deletion_blocks
        )
        with pytest.raises(StaleStateVersion):
            await controls.change(
                service(repo), OWNER, removal, workshop=empty_workshop
            )

    async def save(row):
        async with db() as s:
            return await editor.decide(
                service(WorkbenchRepository(s)), OWNER, row.draft_id, decision(row)
            )

    results = await asyncio.gather(*(save(r) for r in copies), return_exceptions=True)
    [pending] = [
        r
        for r, res in zip(copies, results, strict=True)
        if isinstance(res, StaleStateVersion)
    ]
    async with db() as s:
        repo = WorkbenchRepository(s)
        latest = await editor.read(repo, OWNER, pending.draft_id)
        assert latest.fields and pending.fields
        assert (
            latest.fields == pending.fields
            and latest.latest
            and latest.latest.version == 2
        )
        assert (
            await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
        ).deletion_blocks == ["drafts"]
        with pytest.raises(StaleStateVersion):
            await editor.write(
                repo,
                OWNER,
                latest.draft_id,
                DraftEdit(
                    revision=1,
                    origin=ProgramTarget(
                        **latest.latest.model_dump(exclude={"removed"})
                    ),
                    fields=latest.fields,
                ),
            )
        reviewed = await editor.write(
            repo,
            OWNER,
            latest.draft_id,
            DraftEdit(
                revision=1, origin=pin, compared=latest.latest, fields=latest.fields
            ),
        )
        assert (
            "drafts"
            in (
                await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
            ).deletion_blocks
        )
        saved = await editor.decide(
            service(repo), OWNER, latest.draft_id, decision(reviewed)
        )
        assert saved.origin == pin and saved.compared == latest.latest
        assert (
            "delete"
            in (
                await controls.preview(repo, OWNER, pin, workshop=empty_workshop)
            ).allowed
        )
        assert (
            saved.saved
            and saved.saved.version == 3
            and saved.saved.name == pending.fields.name
        )
        assert (
            await s.scalar(text("select count(*) from workbench_registry_sources")) == 3
        )


async def test_original_version_is_preserved_when_the_head_moves_or_is_removed(db):
    source = uuid4()
    form = draft("3.13")
    pin = ProgramTarget(source_id=source, version=1, digest=form.content_digest())
    key = uuid4()
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            for v in [1, 2]:
                await repo.register_direct_revision(OWNER, source, v, form)
        first = await editor.write(
            repo, OWNER, key, edit(origin=pin, name="Historical")
        )
        assert first.latest and first.latest.version == 2 and not first.compared
        assert first.fields
        with pytest.raises(StaleStateVersion):
            await editor.decide(service(repo), OWNER, key, decision(first))
        with pytest.raises(StaleStateVersion):
            await editor.candidate(repo, OWNER, key, first.revision, first.stamp)
        with pytest.raises(ValidationError):
            DraftEdit(
                revision=0, origin=pin, compared=first.latest, fields=first.fields
            )
        with pytest.raises(ValidationError):
            DraftEdit(
                revision=1,
                origin=pin,
                compared=first.latest.model_copy(update={"source_id": uuid4()}),
                fields=first.fields,
            )
        for invalid in (
            {"version": 3},
            {"digest": "sha256:" + "1" * 64},
            {"removed": True},
        ):
            with pytest.raises(StaleStateVersion):
                await editor.write(
                    repo,
                    OWNER,
                    key,
                    DraftEdit(
                        revision=1,
                        origin=pin,
                        compared=first.latest.model_copy(update=invalid),
                        fields=first.fields,
                    ),
                )
        second = await editor.write(
            repo,
            OWNER,
            key,
            DraftEdit(
                revision=1, origin=pin, compared=first.latest, fields=first.fields
            ),
        )
        assert second.stamp != first.stamp
        candidate, _, _ = await editor.candidate(
            repo, OWNER, key, second.revision, second.stamp
        )
        assert candidate.origin == pin
        async with repo.transaction():
            await repo.register_direct_revision(OWNER, source, 3, form)
        third = await editor.read(repo, OWNER, key)
        assert third.latest and third.latest.version == 3 and not third.latest.removed
        with pytest.raises(StaleStateVersion):
            await editor.decide(service(repo), OWNER, key, decision(second))
        await controls.change(
            service(repo),
            OWNER,
            await command_for(
                repo, OWNER, pin.model_copy(update={"version": 3}), "delete"
            ),
            workshop=empty_workshop,
        )
        with pytest.raises(StaleStateVersion):
            await editor.write(
                repo,
                OWNER,
                key,
                DraftEdit(
                    revision=2, origin=pin, compared=third.latest, fields=first.fields
                ),
            )
        refreshed = await editor.read(repo, OWNER, key)
        assert refreshed.latest and refreshed.latest.removed
        final = await editor.write(
            repo,
            OWNER,
            key,
            DraftEdit(
                revision=2, origin=pin, compared=refreshed.latest, fields=first.fields
            ),
        )
        cmd = decision(final)
        receipt = await editor.decide(service(repo), OWNER, key, cmd)
        assert receipt.origin == pin and receipt.compared == refreshed.latest
        assert receipt.saved and receipt.saved.version == 4
        assert receipt == await editor.decide(service(repo), OWNER, key, cmd)
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_registry_sources")) == 4
        )


async def test_late_write_cannot_reopen_discarded_draft_or_erase_other_edits(db):
    key = uuid4()

    async def update(change):
        async with db() as s:
            return await editor.write(WorkbenchRepository(s), OWNER, key, change)

    first = await update(edit())
    updates = [edit(1, name="A"), edit(1, name="B")]
    results = await asyncio.gather(
        *(update(x) for x in updates), return_exceptions=True
    )
    assert sum(isinstance(x, StaleStateVersion) for x in results) == 1
    async with db() as s:
        repo = WorkbenchRepository(s)
        with pytest.raises(StaleStateVersion):
            await editor.decide(service(repo), OWNER, key, decision(first))
        row = await editor.read(repo, OWNER, key)
        assert row.revision == 2 and row.fields and row.fields.name in {"A", "B"}
        cmd = decision(row, "discard")
        closed = await editor.decide(service(repo), OWNER, key, cmd)
        assert (
            not closed.saved
            and not closed.fields
            and closed.operation_id == cmd.operation_id
        )
        assert await editor.decide(service(repo), OWNER, key, cmd) == closed
        with pytest.raises(StaleStateVersion):
            await update(edit(2))
        assert not await s.scalar(
            text("select count(*) from workbench_registry_sources")
        )


async def test_receipt_failure_rolls_back_private_version_and_keeps_work(
    db, monkeypatch
):
    async with db() as s:
        repo = WorkbenchRepository(s)
        row = await editor.write(repo, OWNER, uuid4(), edit())
        close = repo.close_draft

        async def fail(*args, **kwargs):
            await close(*args, **kwargs)
            raise RuntimeError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(repo, "close_draft", fail)
            with pytest.raises(RuntimeError):
                await editor.decide(service(repo), OWNER, row.draft_id, decision(row))
        assert await editor.read(repo, OWNER, row.draft_id) == row
        assert not await s.scalar(
            text("select count(*) from workbench_registry_sources")
        )
        async with repo.transaction():
            await s.execute(
                text(
                    """UPDATE workbench_program_drafts SET fields=jsonb_set(fields,'{name}','"changed"')"""
                )
            )
        with pytest.raises(StaleStateVersion):
            await editor.decide(service(repo), OWNER, row.draft_id, decision(row))
