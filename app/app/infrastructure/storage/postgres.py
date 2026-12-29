import logging
from functools import lru_cache

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.infrastructure.storage.capacity import (
    DEFAULT_POOL,
    LIMITS,
    Pool,
    Process,
    request_pool,
)
from core.config import get_settings

logger = logging.getLogger(__name__)


def make_session_factory(bind: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """这个应用所有数据库会话的唯一做法。测试也从这里取，生产和测试才是同一种会话。

    `expire_on_commit=False`：异步会话里，提交之后再读已加载对象的属性不能触发隐式
    查库（那会报 `MissingGreenlet`）。提交不让对象过期；要别的事务写进去的新值，
    显式 `refresh` 或重新查询。
    """
    return async_sessionmaker(
        bind=bind,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


class Postgres:
    def __init__(self) -> None:
        self._process: Process | None = None
        self._engines: dict[Pool, AsyncEngine] = {}
        self._factories: dict[Pool, async_sessionmaker[AsyncSession]] = {}
        self._settings = get_settings()

    def _engine_for(self, process: Process, pool: Pool, capacity: int) -> AsyncEngine:
        return create_async_engine(
            self._settings.database_url,
            echo=False,
            hide_parameters=True,
            pool_pre_ping=True,
            pool_size=capacity,
            max_overflow=0,
            pool_timeout=2,
            connect_args={
                "server_settings": {
                    "application_name": f"knowbench.{process}.{pool}",
                    **(
                        {"statement_timeout": "5000", "lock_timeout": "1000"}
                        if pool == Pool.REPORT
                        else {}
                    ),
                }
            },
        )

    async def init(self, process: Process = Process.WORKER) -> None:
        if self._process is not None:
            if process != self._process:
                raise RuntimeError(
                    "The database process role cannot change while active"
                )
            return
        try:
            for pool, capacity in LIMITS[process].items():
                engine = self._engine_for(process, pool, capacity)
                self._engines[pool] = engine
                self._factories[pool] = make_session_factory(engine)
            self._process = process
        except Exception as exc:
            logger.error("postgres_initialization_failed type=%s", type(exc).__name__)
            await self.shutdown()
            raise

    async def shutdown(self) -> None:
        for engine in self._engines.values():
            await engine.dispose()
        self._engines.clear()
        self._factories.clear()
        self._process = None
        get_postgres.cache_clear()

    def sessions(self, pool: Pool) -> async_sessionmaker[AsyncSession]:
        if pool not in self._factories:
            raise RuntimeError("Database pool unavailable for this process")
        return self._factories[pool]

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self._process is None:
            raise RuntimeError("Postgres未初始化")
        return self.sessions(request_pool.get() or DEFAULT_POOL[self._process])


@lru_cache
def get_postgres() -> Postgres:
    return Postgres()


async def get_db_session():
    async with get_postgres().session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
