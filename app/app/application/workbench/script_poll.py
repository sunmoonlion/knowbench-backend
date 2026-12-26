"""Poll each original Job independently. Never replay a dispatch on a read failure."""

import logging
from collections.abc import Awaitable
from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.errors import WorkbenchError


async def poll(
    repo: WorkbenchStore,
    call: dict[str, Any],
    observation: Awaitable[None],
    *,
    metered: bool,
) -> None:
    try:
        await observation
    except (WorkbenchError, ValueError) as exc:
        if metered:
            await repo.record_call_poll(
                call, "receipt_conflict:" + type(exc).__name__[:80], 3600
            )
            return
        problem = type(exc).__name__
    except OSError as exc:
        problem = type(exc).__name__
    except Exception as exc:
        # Isolate a single broken Job without logging any of its inputs or results.
        problem = type(exc).__name__
        logging.getLogger(__name__).error("Script collector fault (%s)", problem)
    else:
        if metered:
            await repo.record_call_poll(call)
        return
    await repo.record_call_poll(call, "collector_unavailable:" + problem[:80], 15)
