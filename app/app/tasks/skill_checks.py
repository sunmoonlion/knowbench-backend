"""Periodic public Skill metadata checks with no browser or execution credentials."""

import asyncio

from app.application.workbench.skill_checks import check_source
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.infrastructure.workbench.skill_sources import GitHubSkills
from app.worker import celery_app


async def _run():
    postgres = get_postgres()
    await postgres.init()
    try:
        async with postgres.session_factory() as session:
            return await check_source(WorkbenchRepository(session), GitHubSkills())
    finally:
        await postgres.shutdown()


@celery_app.task(name="app.tasks.skill_checks.inspect_source")
def inspect_source():
    return asyncio.run(_run())
