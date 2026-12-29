"""工作台数据库会话和事务。各类记录的读写由所属仓储实现。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.workbench.action_receipts import ActionReceipts
from app.infrastructure.workbench.agent_onboarding import AgentOnboardingRepository
from app.infrastructure.workbench.authorization_repository import (
    AuthorizationRepositoryMixin,
)
from app.infrastructure.workbench.call_repository import CallRepositoryMixin
from app.infrastructure.workbench.capability_repository import (
    CapabilityRepositoryMixin,
)
from app.infrastructure.workbench.commission_budget import (
    CommissionBudgets,
)
from app.infrastructure.workbench.device_sessions import DeviceSessions
from app.infrastructure.workbench.dispatch_claims import DispatchClaims
from app.infrastructure.workbench.engine_approvals import EngineApprovals
from app.infrastructure.workbench.execution_recovery import ExecutionRecovery
from app.infrastructure.workbench.expert_continuity import (
    ExpertContinuityRepositoryMixin,
)
from app.infrastructure.workbench.formal_method_repository import (
    FormalMethodRepositoryMixin,
)
from app.infrastructure.workbench.interaction_records import InteractionRecords
from app.infrastructure.workbench.method_trials import MethodTrials
from app.infrastructure.workbench.model_connections import (
    ModelConnections,
)
from app.infrastructure.workbench.operation_needs import OperationNeedRepository
from app.infrastructure.workbench.personal_preferences import PersonalPreferences
from app.infrastructure.workbench.program_repository import (
    ProgramRepositoryMixin,
)
from app.infrastructure.workbench.project_sessions import ProjectSessions
from app.infrastructure.workbench.resource_grants import ResourceGrantsRepository
from app.infrastructure.workbench.resource_handoffs import ResourceHandoffRepository
from app.infrastructure.workbench.resource_history import ResourceHistoryRepository
from app.infrastructure.workbench.resource_returns import ResourceReturnRepository
from app.infrastructure.workbench.runner_leases import RunnerLeases
from app.infrastructure.workbench.script_holds import ScriptHolds
from app.infrastructure.workbench.session_events import SessionEvents
from app.infrastructure.workbench.supply_handovers import SupplyHandovers
from app.infrastructure.workbench.task_attempts import TaskAttempts
from app.infrastructure.workbench.turn_control import TurnControl
from app.infrastructure.workbench.turn_selection import TurnSelection
from app.infrastructure.workbench.upstream_leases import UpstreamLeases
from app.infrastructure.workbench.usage_ledger import UsageLedger
from app.infrastructure.workbench.usage_origins import UsageOrigins
from app.infrastructure.workbench.workspace_lookups import WorkspaceLookups


class WorkbenchRepository(
    AgentOnboardingRepository,
    WorkspaceLookups,
    ScriptHolds,
    CommissionBudgets,
    ModelConnections,
    ResourceHistoryRepository,
    UpstreamLeases,
    UsageOrigins,
    ResourceReturnRepository,
    ResourceHandoffRepository,
    OperationNeedRepository,
    ResourceGrantsRepository,
    ExpertContinuityRepositoryMixin,
    CapabilityRepositoryMixin,
    TurnSelection,
    ActionReceipts,
    CallRepositoryMixin,
    AuthorizationRepositoryMixin,
    FormalMethodRepositoryMixin,
    ProgramRepositoryMixin,
    DeviceSessions,
    ProjectSessions,
    SessionEvents,
    DispatchClaims,
    TurnControl,
    TaskAttempts,
    InteractionRecords,
    MethodTrials,
    SupplyHandovers,
    PersonalPreferences,
    UsageLedger,
    EngineApprovals,
    RunnerLeases,
    ExecutionRecovery,
):
    def __init__(self, session: AsyncSession, *, browser_view: bool = False):
        from app.domain.workbench.tool_operations import OperationCatalog

        self.default_catalog = OperationCatalog()
        self.session = session
        self.browser_view = browser_view
        self._depth = 0

    @asynccontextmanager
    async def transaction(self, *, independent: bool = False):
        outer = self._depth == 0
        if independent and not outer:
            raise RuntimeError("This operation must commit before returning")
        self._depth += 1
        try:
            yield
            if outer:
                await self.session.commit()
        except BaseException:
            if outer:
                await self.session.rollback()
            raise
        finally:
            self._depth -= 1

    async def commit(self) -> None:
        await self.session.commit()

    async def flush(self) -> None:
        await self.session.flush()


class SqlWorkbenchStores:
    """端口 `WorkbenchStores` 的实现：每个工作单元一个数据库会话、一个仓储。"""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self._sessions = session_factory

    @asynccontextmanager
    async def __call__(self):
        async with self._sessions() as session:
            yield WorkbenchRepository(session)
