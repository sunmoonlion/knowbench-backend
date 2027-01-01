"""Execution constraints survive registration, grouping and scene selection."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from test_capabilities_db import OWNER, service
from test_formal_script_execution_db import script_setup
from test_program_drafts_db import decision, edit
from test_workbench_ledger_db import db as db

from app.application.workbench import (
    conversation_programs,
    program_drafts,
    resource_catalog,
)
from app.application.workbench.turn_programs import descriptor
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.resource_catalog import ResourceQuery, ResourceSearch
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_three_versions_grouped_without_losing_the_caller_limit(db):
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        previous = None
        versions = []
        for num, limit in enumerate(("codex", None, None), 1):
            row = await program_drafts.write(
                repo, OWNER, uuid4(), edit(origin=previous, caller_limit=limit)
            )
            assert row.fields and row.fields.caller_limit == limit
            saved = (
                await program_drafts.decide(
                    service(repo), OWNER, row.draft_id, decision(row)
                )
            ).saved
            assert saved and saved.program_contract
            assert saved.program_contract.caller_limit == limit
            versions.append(saved.program_pin())
            assert saved.version == num
            previous = ProgramTarget(
                source_id=saved.source_id, version=num, digest=saved.digest
            )
            page = await resource_catalog.search(
                svc, OWNER, ResourceSearch.model_validate({"kind": "program"})
            )
            [group] = page.items
            assert group.version_count == num
            assert group.program_callers == ("codex" if num == 1 else "varies")
        first, second, third = versions
        assert first.digest == second.digest == third.digest
        assert first.contract_digest != second.contract_digest == third.contract_digest
        readings = await repo.program_versions(OWNER, first.source_id, 3)
        assert [v["program_contract"].get("caller_limit") for v in readings] == [
            None,
            None,
            "codex",
        ]


async def test_runtime_only_program_never_offered_as_a_codex_tool(db):
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        row = await program_drafts.write(
            repo, OWNER, uuid4(), edit(caller_limit="runtime")
        )
        saved = (
            await program_drafts.decide(
                service(repo), OWNER, row.draft_id, decision(row)
            )
        ).saved
        assert saved
        [item] = (
            await conversation_programs.search(repo, OWNER, ResourceQuery(), None)
        ).items
        assert item.status == "unavailable"
        selection = dict(item.pin.model_dump(mode="json"), scope="turn")
        with pytest.raises(StaleStateVersion):
            await conversation_programs.review_selection(
                repo, OWNER, [selection], saving=True
            )
        with pytest.raises(CapabilityError):
            await descriptor(svc, OWNER, selection)


async def test_workshop_cannot_forge_a_runtime_recipe_for_codex_only(db):
    async def prepare(source_id, program):
        contract = program.program_contract.model_copy(
            update=dict(caller_limit="codex")
        )
        async with db() as session:
            repo = WorkbenchRepository(session)
            async with repo.transaction():
                await repo.register_direct_revision(
                    OWNER,
                    source_id,
                    1,
                    program.model_copy(update=dict(program_contract=contract)),
                )
        return 1, ()

    with pytest.raises(CapabilityError, match="selected caller"):
        await script_setup(db, prepare_program=prepare)
    async with db() as session:
        assert await session.scalar(text("SELECT count(*) FROM workbench_calls")) == 0
