"""One immutable release, caller-pinned entry and receipt."""

import runpy
from copy import deepcopy
from pathlib import Path
from uuid import UUID

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from examples.fulfillment.prepare import arguments
from sqlalchemy.exc import DBAPIError
from test_fulfillment_example import multiple_entries
from test_program_entrypoints import (
    DATES,
    FUNCTION,
    OPTIONS,
    STDIN,
    mapped_contract,
    revision,
)
from test_registry_source_tasks_db import setup
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db

from app.application.workbench.conversation_programs import review_selection, search
from app.application.workbench.program_trials import history
from app.application.workbench.resource_history import detail
from app.application.workbench.source_tasks import preview, submit
from app.domain.workbench.errors import IdempotencyConflict, StaleStateVersion
from app.domain.workbench.program_execution import program_input
from app.domain.workbench.registry_sources import ProgramContract
from app.domain.workbench.resource_catalog import ResourceQuery
from app.domain.workbench.source_tasks import (
    InvalidTrialInput,
    TrialApproval,
    trial_target,
)
from app.infrastructure.workbench.repository import WorkbenchRepository


def multi():
    return ProgramContract.model_validate(
        {
            **mapped_contract(OPTIONS).model_dump(),
            "alternatives": [mapped_contract(FUNCTION).entrypoint.model_dump()],
        }
    )


def test_exact_choice_or_only_entry():
    source = revision(OPTIONS, "print(1)")
    original = source.program_pin()
    assert source.program_contract
    assert "alternatives" not in source.program_contract.model_dump()
    assert source.program_contract.resolve_entry(None).kind == "cli"
    assert source.program_contract.resolve_entry("nested/difference.py").kind == "cli"
    source = source.model_copy(update={"program_contract": multi()})
    assert source.program_pin().contract_digest != original.contract_digest
    assert source.program_pin().digest == original.digest
    for key in [
        None,
        "nested/difference.py",
        "function",
        "function:other",
        "script_file",
        "",
    ]:
        with pytest.raises(ValueError):
            program_input(source, DATES, entry_key=key)
    for key, kind in [("cli", "cli"), ("function:elapsed", "function")]:
        frame = program_input(source, DATES, entry_key=key)
        assert frame["invocation"]["kind"] == kind
        assert frame["path"] == "nested/difference.py"
        assert len(frame["files"]) == 1


def test_every_additional_mapping_checked():
    config = multi().model_dump(mode="json")
    for value in [
        mapped_contract(STDIN).entrypoint.model_dump(),
        {**config["alternatives"][0], "path": "other.py"},
        {**config["alternatives"][0], "bindings": {"start_date": "start"}},
    ]:
        invalid = deepcopy(config)
        invalid["alternatives"] = [value]
        with pytest.raises(ValueError):
            ProgramContract.model_validate(invalid)


async def test_one_choice_and_one_approval_cannot_be_reused_for_another_entry(db):
    source = multiple_entries()
    _, req, factory, executor = await setup(
        db,
        "script",
        script=source.content,
        contract=source.program_contract,
        arguments=arguments(),
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        svc = factory(repo)
        [item] = (await search(repo, OWNER, ResourceQuery(), None)).items
        assert item.entries == ("script_file", "cli", "function:fulfillment")
        assert item.pin.entry_key is None
        for key in (None, "function:other", "fulfillment.py", *item.entries):
            raw = dict(item.pin.model_dump(), scope="turn", entry_key=key)
            sample = req.model_copy(update={"entry_key": key})
            if key not in item.entries:
                with pytest.raises(StaleStateVersion):
                    await review_selection(repo, OWNER, [raw], saving=True)
                with pytest.raises(InvalidTrialInput):
                    await preview(svc, OWNER, sample)
                continue
            [pinned] = await review_selection(repo, OWNER, [raw], saving=True)
            assert pinned.pin.entry_key == key
            assert pinned.entry == key.split(":")[0]
        fn = req.model_copy(update={"entry_key": "function:fulfillment"})
        cli = req.model_copy(update={"entry_key": "cli"})
        offer = await preview(svc, OWNER, fn)
        assert offer.entry_key == fn.entry_key
        assert offer.basis != (await preview(svc, OWNER, cli)).basis
        approved = TrialApproval(**fn.model_dump(), basis=offer.basis)
        changed = TrialApproval(**cli.model_dump(), basis=offer.basis)
        with pytest.raises(StaleStateVersion):
            await submit(svc, OWNER, changed)
        tid = await submit(svc, OWNER, approved)
        assert await submit(svc, OWNER, approved) == tid
        with pytest.raises(IdempotencyConflict):
            await submit(svc, OWNER, changed)
        row = await history(repo, OWNER, trial_target(req), trial_id=req.trial_id)
        assert row and str(row.task_id) == tid
        assert row.entry == "function" and row.entry_key == fn.entry_key
        record = await detail(repo, OWNER, UUID(tid))
        assert record.action == fn.entry_key

        def downgrade(s):
            path = (
                Path(__file__).resolve().parents[1]
                / "alembic/versions/20261221_0166_program_entries.py"
            )
            with Operations.context(MigrationContext.configure(s.connection())):
                runpy.run_path(str(path))["downgrade"]()

        with pytest.raises(DBAPIError, match="Preserve program entries"):
            async with session.begin_nested():
                await session.run_sync(downgrade)
        assert not executor.calls
