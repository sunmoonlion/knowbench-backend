"""The runner can collect original receipts, never dispatch a preparation."""

import asyncio
import logging

from app.application.workbench.environment_checks import executor_key, reconcile
from app.infrastructure.workbench.environment_checks import EnvironmentChecks

logger = logging.getLogger(__name__)


async def collect_checks(factory, executor, stopping):
    key = executor_key(executor)
    while not stopping.is_set():
        try:
            async with factory() as db:
                repo = EnvironmentChecks(db)
                check = await repo.due(key)
                if check:
                    await reconcile(repo, executor, check)
                    continue
        except Exception as exc:
            logger.warning("Environment receipt pending: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stopping.wait(), 3)
        except TimeoutError:
            pass
