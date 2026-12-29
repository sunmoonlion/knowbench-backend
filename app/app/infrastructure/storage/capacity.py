"""Hard process limits. No pool may borrow another role's connections."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum


class Pool(StrEnum):
    INTERACTIVE = "interactive"
    CONTROL = "control"
    EXECUTION = "execution"
    STREAM = "stream"
    REPORT = "report"
    MAINTENANCE = "maintenance"
    METERING = "metering"


class Process(StrEnum):
    API = "api"
    RUNNER = "runner"
    WORKER = "worker"


# Per process including all overflow (zero). Worker tasks and CLI use their
# own short-lived pools. Keep transactions used for recovery off the job pool.
LIMITS = {
    Process.API: {
        Pool.INTERACTIVE: 4,
        Pool.CONTROL: 2,
        Pool.STREAM: 1,
        Pool.REPORT: 2,
        Pool.EXECUTION: 2,
    },
    Process.RUNNER: {Pool.EXECUTION: 5, Pool.MAINTENANCE: 2, Pool.METERING: 1},
    Process.WORKER: {Pool.MAINTENANCE: 1},
}
DEFAULT_POOL = {
    Process.API: Pool.INTERACTIVE,
    Process.RUNNER: Pool.EXECUTION,
    Process.WORKER: Pool.MAINTENANCE,
}
request_pool: ContextVar[Pool | None] = ContextVar("request_pool", default=None)


@contextmanager
def borrow_from(pool: Pool) -> Iterator[None]:
    token = request_pool.set(pool)
    try:
        yield
    finally:
        request_pool.reset(token)
