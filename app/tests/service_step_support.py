"""Verify the original execution after a real three-step commission delivery."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from test_workbench_ledger_db import OWNER

from app.application.dto.visit_snapshot import Visitor
from app.application.errors.exceptions import NotFoundError
from app.application.workbench.commission_view import task_location
from app.infrastructure.repositories import visit_position as location
from app.infrastructure.workbench.issue_step import step_facts
from app.infrastructure.workbench.repository import WorkbenchRepository


async def verify_step(db, monkeypatch, task):
    monkeypatch.setattr(
        location, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    key = UUID(task)
    owner = UUID(OWNER)
    async with db.begin() as s:
        repo = WorkbenchRepository(s)
        source = await task_location(repo, str(owner), task)
        user = Visitor(owner, "https://example.test", OWNER)
        initial = await repo.get_task(task)

    page = f"workbench/projects/{source['project_id']}/c/{source['session_id']}"
    root = source["commission_id"]
    assert root != task
    selected = await location.inspect_position(user, page, {"commission": root})
    assert selected == await location.linked_position(user, "task", key)
    for query in (
        dict(commission=task),
        dict(commission=root, report=str(uuid4())),
        dict(commission=root, resource=str(uuid4())),
    ):
        with pytest.raises(NotFoundError):
            await location.inspect_position(user, page, query)

    async with db() as s:
        facts = await step_facts(s, owner, key, initial["state_version"])
        assert await step_facts(s, owner, key, initial["state_version"] - 1) == {}
        step = facts["reported_step"]
        assert step["number"] == step["total"] == 3 and step["slot"] == "second"
        assert "private assessment" not in str(facts)
        assert initial == await WorkbenchRepository(s).get_task(task)
