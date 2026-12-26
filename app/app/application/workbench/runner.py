"""runner：第五个进程角色。对每个沙箱保持一条到 app-server 的连接；把通知投影成 Session 事件；
执行网页接口排进 workbench_commands 的命令；把 app-server 的审批请求按方向盘路由。

它不做业务判断：状态、方向盘、Interaction 全经账房（Ledger / SessionService）；这里只是连接与搬运。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from app.application.ports.workbench import (
    AppServerConnection,
    AppServerConnector,
    AppServerError,
    EventPublisher,
    WorkbenchStore,
    WorkbenchStores,
)
from app.application.workbench import (
    cleanup_observation,
    collaboration_runtime,
    native_mcp,
    operation_needs,
    runner_observation,
    turn_recovery,
)
from app.application.workbench.catalog import retirement_code
from app.application.workbench.default_agent import Assignment, DefaultAgent
from app.application.workbench.deliverable_check import DeliverableCheck
from app.application.workbench.execution_evidence import tool_snapshot, with_family
from app.application.workbench.execution_plan import (
    active_method_step,
    display_for_task,
    execution_for_task,
    is_dynamic,
)
from app.application.workbench.expert_data import data_session_note
from app.application.workbench.ledger import Ledger
from app.application.workbench.method_tools import bind_turn, capture_attempt
from app.application.workbench.runtime_tools import (
    declared_data_tools,
    mounted_session_tools,
    unavailable_data_tools,
)
from app.application.workbench.session_service import SessionService
from app.application.workbench.task_runtime import TaskRuntime
from app.application.workbench.turn import TurnResult
from app.application.workbench.turn_models import (
    RouteWithheld,
    mount_identity,
    require_turn_route,
)
from app.domain.workbench import hierarchical_planning as htn
from app.domain.workbench import native_approval, step_progress
from app.domain.workbench.ai_roles import DEFAULT_MODEL, RoleUnavailable
from app.domain.workbench.capabilities import disabled_mcp_config
from app.domain.workbench.compute_progress import (
    MISSING_TASK_MESSAGE,
    ComputeProgressGuard,
)
from app.domain.workbench.data_planning import (
    DATA_PLAN_SECONDS,
    DATA_STEP_ID,
    DataPlanningGuard,
)
from app.domain.workbench.deliverables import changed_paths
from app.domain.workbench.errors import (
    MethodPlanInvalid,
    NotFound,
    StaleStateVersion,
    WheelHeldByOther,
)
from app.domain.workbench.expert_lookup import LOOKUP_SECONDS, LookupGuard
from app.domain.workbench.memory import memory_note
from app.domain.workbench.method_plan import PLAN_STEP
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.native_permissions import inside, permission_profile
from app.domain.workbench.native_registry import (
    MCP_ELICITATION,
    MCP_TOOL_CALL,
    NATIVE_REQUESTS,
    native_event_payload,
)
from app.domain.workbench.native_target import (
    pinned_runtime,
    target_agrees,
    thread_agrees,
    thread_route_agrees,
)
from app.domain.workbench.packs import SEALED_INPUT
from app.domain.workbench.pricing import (
    Price,
    PriceList,
    PriceSource,
    Usage,
    cost_of,
    price_view,
    resolve_prices,
    usage_since_receipts,
)
from app.domain.workbench.projects import (
    CODEX_VERSION,
    THREAD_CONFIG,
    ExecutionScene,
    link_online,
    mode_note,
    mode_of,
    thread_settings,
    turn_settings,
)
from app.domain.workbench.scheduling import LOOKUP_PROFILE
from app.domain.workbench.states import (
    TASK_TERMINAL,
    InvalidTransition,
    TaskState,
    WaitingReason,
    Wheel,
)
from app.domain.workbench.step_progress import StepProgressGuard
from app.domain.workbench.tool_policy import (
    DECISION_CANCEL,
    DECISION_DECLINE,
    classify,
    decide,
    dependents,
    requires_file_review,
)

log = logging.getLogger(__name__)
_CONNECTION_LOST = object()

# 收尾没人推的委托：停下残留那一轮后，最多等它确认停下这么久；确认不了先占着项目（0034 §三.1）
STOP_CONFIRM_SECONDS = 60
# 对账连着出错这么多轮，记错误日志
RECONCILE_ALERT_ROUNDS = 3

# 不落库的流式通知（条目级事件才进 Session 事件，persistence.md）
# 增量不入账：成段的内容在 item/completed 里。0.155.1 的名字有 …/delta、…/outputDelta、…/summaryTextDelta 等
_SKIP_SUFFIXES = ("/delta", "Delta")
_KIND_BY_PREFIX = (
    ("thread/environment/", "environment"),
    ("thread/tokenUsage", "usage"),
    ("thread/", "thread"),
    ("turn/", "turn"),
    ("item/", "item"),
    ("error", "error"),
)


def event_kind(method: str) -> str:
    for prefix, kind in _KIND_BY_PREFIX:
        if method.startswith(prefix):
            return kind
    return "other"


# app-server 说"这条线程没了"的两种文案：内存里没有（turn/start）与盘上没有 rollout（thread/resume，
# Codex 0.155 thread-store/local/read_thread.rs）。KIND 14：只认前者，后者没走兜底，命令直接失败
_THREAD_GONE = ("thread not found", "no rollout found")


def thread_gone(exc: AppServerError) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in _THREAD_GONE)


def thread_id_of(params: dict[str, Any]) -> str | None:
    for path in (
        ("threadId",),
        ("thread", "id"),
        ("turn", "threadId"),
        ("item", "threadId"),
    ):
        cur: Any = params
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
            if cur is None:
                break
        if isinstance(cur, str):
            return cur
    return None


def _start_receipt(result: object, thread_id: str) -> dict[str, Any] | None:
    # Codex may omit the thread on this RPC. Any echoed id must agree with
    # the request, including on bridges that include it on both levels.
    if (
        not isinstance(result, dict)
        or not target_agrees(result, thread_id=thread_id)
        or result.get("threadId", thread_id) != thread_id
    ):
        return None
    turn = result.get("turn")
    if not isinstance(turn, dict) or turn.get("threadId", thread_id) != thread_id:
        return None
    tid = turn.get("id")
    if not isinstance(tid, str) or not tid.strip() or result.get("turnId", tid) != tid:
        return None
    return turn


def _unsent_turn(
    message: str = "模型连接或沙箱已变化，未启动模型。请重新核对本次选择。",
) -> TurnResult:
    return TurnResult(
        turn_id=None,
        final_text=None,
        tokens={},
        cost=Decimal("0"),
        error=message,
        platform_failure=True,
        not_started=True,
        usage_known=True,
    )


@dataclass(frozen=True)
class TurnPlan:
    """这一轮怎么发：四样设置，以及这一轮属于哪种情形。"""

    settings: dict[str, Any] = field(default_factory=dict)
    mode: str | None = None
    directory: str | None = None
    session_id: str | None = None
    # 关于这位用户的几条事实（长期记忆，0019 §四）：和情形说明一起插进线里，变了就再插一次
    facts: str | None = None
    duty: str | None = None

    async def assigned(
        self, assignment: Assignment, stores, session, *, probe_task=None, linked=None
    ) -> TurnPlan:
        role = assignment.require_role()
        route = assignment.planned_model
        if not self.mode or not route:
            raise RoleUnavailable()
        async with stores() as repo:
            if probe_task is None:
                await require_turn_route(repo, session, assignment)
            else:
                from app.application.workbench.trial_models import require_probe_route

                await require_probe_route(repo, probe_task, session, assignment, linked)
        return replace(
            self,
            settings={**self.settings, "model": route.model},
            duty=role.instruction,
        )

    @property
    def signature(self) -> str | None:
        if self.mode is None:
            return None
        digest = hashlib.sha256(repr((self.facts, self.duty)).encode()).hexdigest()[:12]
        return f"{self.mode}|{self.directory or ''}|{digest}"


class SandboxLink:
    """一个沙箱一条连接。"""

    def __init__(self, runner: Runner, sandbox: dict[str, Any]):
        self.runner = runner
        self.sandbox = sandbox
        self.provider = DEFAULT_MODEL.provider
        self.initial_model = DEFAULT_MODEL.model
        self.sandbox_id = str(sandbox["id"])
        self.generation: str | None = None
        self.channel_id = str(uuid4())
        self.pending_bindings: dict[str, str] = {}
        self._observed_turns: dict[tuple[str, str], None] = {}
        self.client: AppServerConnection | None = None
        self.threads: dict[str, str] = {}  # thread_id -> session_id
        self.session_targets: dict[
            str, str
        ] = {}  # One logical Agent per session on this link.
        # 当前这条连接对面的 app-server 进程已经装载的线程。沙箱回收再拉起是新进程，盘上的 rollout 还在、
        # 内存里没有：turn/start 前要先 thread/resume（KIND 2026-09-26 第 13 轮：401 修好后改报 thread not found）
        self.live_threads: set[str] = set()
        # Applied runtime configuration, not business state. Cleared on reconnect:
        # a live app-server can otherwise retain the previous stage's search mode.
        self.search_scopes: dict[str, tuple[bool, bool]] = {}
        # 每条线上一次向模型说明的情形。进程重启后会再说一次，多说一次无妨
        self.announced: dict[str, str] = {}
        # 每条线用的是哪个模型（起线、重新装载线时对面告诉我们的）：算钱要按它的单价
        self.models: dict[str, str] = {}
        # 每条线正在跑的那一轮：用户点停止时要知道停哪一轮
        self.active_turns: dict[str, str] = {}
        # A single socket carries multiple threads. The native turn id only
        # identifies a turn within its own thread, including during reconnect.
        self.turn_usage: dict[tuple[str, str], Usage] = {}
        self.pending_approvals: dict[
            str, asyncio.Future
        ] = {}  # request_id -> future(response dict: decision / answer / answers)
        # 等人答的那一问属于哪条线：专家被取消时，只放掉这条线上的（同一台机器上别的对话不动）
        self.pending_threads: dict[str, tuple[str, str | None]] = {}
        # 被「取消委托」放掉的那几问：它们不再等人，也不再去关待办（待办已随委托关掉）
        self.released: set[str] = set()
        # 那一轮已经结束、还挂着的审批与提问：放掉，不当成用户停下，也不再去中断那条线（新的一轮）
        self.turn_over: set[str] = set()
        # 每条线上等人答的时间（秒）：这段时间不算进这一步的时限（0034 后补）
        self._waits_open: dict[str, int] = {}
        self._wait_since: dict[str, float] = {}
        self._waited: dict[str, float] = {}
        self.capability_config: dict[str, dict[str, Any]] = {}
        self.capability_scopes: dict[str, str] = {}
        self.capability_finished: dict[tuple[str, str], bool] = {}
        self._lock = asyncio.Lock()
        self.turn_waiters: dict[tuple[str, str], dict[str, Any]] = {}
        # 用户在审批面点了「停下」（或等不到人）：这条线这一轮是被人停的，不是出错。
        # thread_id -> {"note": 用户附的话, "source": user / timeout}
        self.user_stops: dict[str, dict[str, Any]] = {}

    def _remember_turn(self, thread: str, turn: str) -> None:
        key = thread, turn
        self._observed_turns[key] = None
        if len(self._observed_turns) > 256:
            self._observed_turns.pop(next(iter(self._observed_turns)))

    async def _still_held(self, repo: WorkbenchStore, *, lock: bool = False) -> bool:
        return (
            self.generation is not None
            and self.generation
            == await repo.sandbox_generation(
                self.sandbox_id, runner_id=self.runner.runner_id, lock=lock
            )
        )

    async def _require_held(self, repo: WorkbenchStore) -> None:
        if not await self._still_held(repo, lock=True):
            raise ConnectionError("Sandbox channel lease changed")

    @asynccontextmanager
    async def _channel_transaction(self, repo: WorkbenchStore):
        async with repo.transaction():
            if self.generation is not None:
                await self._require_held(repo)
            yield

    async def ensure_connected(self) -> AppServerConnection:
        async with self._lock:
            if self.client is not None and self.client.connected:
                return self.client
            if self.client is not None:
                await self.client.close()
            self.live_threads.clear()
            self.search_scopes.clear()
            self.capability_config.clear()
            self.capability_scopes.clear()
            # 旧连接上等着答的工具审批随连接没了（app-server 那边的请求也没了，Codex 会重问）：
            # 每次真的建一条新连接都作废一次，同一进程里断了再连也算（0034 §三.2）
            for fut in list(self.pending_approvals.values()):
                if not fut.done():
                    fut.set_result(_CONNECTION_LOST)
            self.generation = await self.runner.start_channel(
                self.sandbox_id, self.generation
            )

            async def before_send() -> None:
                async with self.runner.stores() as repo:
                    if not await self._still_held(repo) or self.client is not client:
                        raise ConnectionError("Sandbox channel lease changed")

            async def receive(rid: Any, method: str, params: dict[str, Any]) -> None:
                try:
                    await before_send()
                except ConnectionError:
                    await client.respond_error(
                        rid, -32600, "Sandbox channel lease changed"
                    )
                    return
                await self.on_server_request(rid, method, params)

            async def notify(method: str, params: dict[str, Any]) -> None:
                if self.client is client:
                    await self.on_notification(method, params)

            client = self.runner.connector.open(
                self.sandbox,
                on_notification=notify,
                on_server_request=receive,
                before_send=before_send,
            )
            self.channel_id = str(uuid4())
            self.client = client
            try:
                await client.connect()
            except BaseException:
                self.client = None
                await client.close()
                raise
            log.info(
                "sandbox link up sandbox=%s url=%s",
                self.sandbox_id,
                self.sandbox["app_server_url"],
            )
            return client

    async def ensure_thread(
        self, thread_id: str, *, control_only: bool = False
    ) -> None:
        """让对面的 app-server 装载这个线程：新进程从盘上 resume；已在跑的线程 resume 等于重新加入，无副作用。
        rollout 不在了（换过持久卷等）会抛 AppServerError（thread not found），由调用方决定要不要另起线程。"""
        if thread_id in self.live_threads:
            return
        client = await self.ensure_connected()
        resumed = await client.request(
            "thread/resume",
            {"threadId": thread_id, "config": dict(THREAD_CONFIG)},
            timeout=60,
        )
        if not thread_agrees(resumed, thread_id):
            raise RuntimeError("Sandbox resumed an unexpected thread")
        # An exact interrupt must survive a provider change. A control-only
        # resume with a mismatched route must never authorize the next turn.
        matches = thread_route_agrees(resumed, provider=self.provider)
        if matches:
            self.remember_model(thread_id, resumed)
            self.live_threads.add(thread_id)
        elif not control_only:
            raise RoleUnavailable()
        # 还在跑的那一轮（上一任 runner 开的）：记下来，接手时才停得下它（0034 §三.2）
        for turn in ((resumed or {}).get("thread") or {}).get("turns") or []:
            if turn.get("status") == "inProgress" and turn.get("id"):
                self.active_turns[thread_id] = str(turn["id"])
                self._remember_turn(thread_id, str(turn["id"]))
        log.info("thread resumed sandbox=%s thread=%s", self.sandbox_id, thread_id)

    async def configure_search_scope(
        self, thread_id: str, *, restricted: bool, supplied_directory: bool = False
    ) -> None:
        """Apply stage-only native search settings before spending a model turn.

        Codex 0.155.1 ignores config overrides when resuming a loaded thread.
        Detach this runner from an idle thread, then resume the same durable
        history with overrides. The runner owns the sandbox connection lease.
        Never archive, delete, fork, interrupt a turn or edit global config.
        This sequence is probed against the pinned binary with a real MCP server.
        """
        scope = (restricted, supplied_directory)
        if self.search_scopes.get(thread_id) == scope:
            return
        client = await self.ensure_connected()
        state = await client.request(
            "thread/read", {"threadId": thread_id, "includeTurns": False}, timeout=10
        )
        self.require_idle(thread_id, state)
        self.search_scopes.pop(thread_id, None)
        detached = await client.request(
            "thread/unsubscribe", {"threadId": thread_id}, timeout=10
        )
        self.live_threads.discard(thread_id)
        if (detached or {}).get("status") not in ("unsubscribed", "notLoaded"):
            raise RuntimeError("stage tool subscription could not be released")
        # Resume serializes the transition on this thread. Do not poll the
        # loaded-thread cache: with MCP it can retain IDs after unsubscribe.
        config = {**THREAD_CONFIG, **self.capability_config.get(thread_id, {})}
        if supplied_directory:
            # Matching and sketching consume the host's authorized snapshot.
            # The legacy discovery server accepts a different task contract.
            config.update(disabled_mcp_config())
            config["mcp_servers.sunmoon_workbench.enabled"] = False
        if restricted:
            config["web_search"] = "disabled"
        resumed = await client.request(
            "thread/resume", {"threadId": thread_id, "config": config}, timeout=60
        )
        if not thread_agrees(resumed, thread_id):
            raise RuntimeError("stage tools resumed an unexpected thread")
        if not thread_route_agrees(resumed, provider=self.provider):
            raise RoleUnavailable()
        self.remember_model(thread_id, resumed)
        self.live_threads.add(thread_id)
        self.search_scopes[thread_id] = scope

    async def configure_formal_probe(self, thread_id: str, *, model: str) -> None:
        from app.application.workbench.runtime_tools import (
            thread_inventory,
            verify_probe_inventory,
        )
        from app.domain.workbench.formal_model import (
            PROBE_CONFIG,
            PROBE_ISOLATION,
            PROBE_SERVER,
            PROBE_TOOL,
        )

        client = await self.ensure_connected()
        if not pinned_runtime(getattr(client, "server_info", None)):
            raise RuntimeError("Unverified Codex version for candidate isolation")
        state = await client.request(
            "thread/read", {"threadId": thread_id, "includeTurns": False}, timeout=10
        )
        thread = (state or {}).get("thread") or {}
        if (
            not thread_agrees(state, thread_id)
            or (thread.get("status") or {}).get("type") != "idle"
        ):
            raise RuntimeError("Cannot verify idle model probe thread")
        features = await client.request("experimentalFeature/list", {}, timeout=10)
        if not isinstance(features, dict) or features.get("nextCursor"):
            raise RuntimeError("Cannot verify model probe startup features")
        actual = {row["name"]: row.get("enabled") for row in features.get("data", [])}
        required = ("multi_agent", "multi_agent_v2", "goals")
        if any(actual.get(name) is not False for name in required):
            raise RuntimeError("Sandbox startup permits extra autonomous tools")
        configuration = await client.request("config/read", {}, timeout=10)
        config_data = (configuration or {}).get("config")
        if not isinstance(config_data, dict) or not isinstance(
            config_data.get("mcp_servers", {}), dict
        ):
            raise RuntimeError("Cannot verify configured MCP servers")
        servers = set(config_data.get("mcp_servers", {}))
        servers.update(row["name"] for row in await thread_inventory(client, thread_id))
        config = {
            **THREAD_CONFIG,
            **PROBE_CONFIG,
            **{
                f"mcp_servers.{name}.enabled": False
                for name in servers
                if name != PROBE_SERVER
            },
            **self.capability_config.get(thread_id, {}),
        }
        if "mcp_servers." + PROBE_SERVER not in config:
            raise RuntimeError("No authenticated candidate tool scope")
        detached = await client.request(
            "thread/unsubscribe", {"threadId": thread_id}, timeout=10
        )
        self.live_threads.discard(thread_id)
        self.search_scopes.pop(thread_id, None)
        if (detached or {}).get("status") not in ("unsubscribed", "notLoaded"):
            raise RuntimeError("Candidate thread could not be released")
        resumed = await client.request(
            "thread/resume",
            {"threadId": thread_id, "config": config, "model": model},
            timeout=60,
        )
        if not thread_agrees(resumed, thread_id):
            raise RuntimeError("Candidate configuration resumed another thread")
        if not thread_route_agrees(
            resumed, provider=self.provider, initial_model=model
        ):
            raise RouteWithheld()
        self.remember_model(thread_id, resumed)
        self.live_threads.add(thread_id)
        inventory = await thread_inventory(client, thread_id)
        verify_probe_inventory(inventory)
        safe_inventory = [
            {
                "name": row["name"],
                "tools": [
                    {"name": tool["name"], "inputSchema": tool.get("inputSchema")}
                    for tool in row["tools"].values()
                ],
                "resources": [],
                "resourceTemplates": [],
                "runtimeStatus": row.get("runtimeStatus"),
                "toolsError": row.get("toolsError"),
            }
            for row in inventory
        ]
        async with self.runner.stores() as repo, repo.transaction():
            session = await repo.get_session_by_thread(thread_id)
            if session is None:
                raise RuntimeError("Candidate thread no longer has a session")
            task = await repo.get_task(str(session["active_task_id"]), for_update=True)
            attempt = await repo.get_attempt(
                str(task["active_attempt_id"]), for_update=True
            )
            refs = attempt.get("refs") or {}
            selected = await repo.capability_selection(
                str(task["owner_actor_id"]), str(task["session_id"])
            )
            candidate = next(
                row for row in safe_inventory if row["name"] == PROBE_SERVER
            )
            if (
                candidate["tools"][0]["inputSchema"]
                != selected["runtime"]["tools"][PROBE_TOOL]["tool"]["inputSchema"]
            ):
                raise RuntimeError(
                    "Candidate tool schema differs from its pinned scope"
                )
            await repo.update_attempt(
                attempt["id"],
                refs={
                    **refs,
                    "formal_model_probe": {
                        **refs.get("formal_model_probe", {}),
                        "isolation": {
                            "version": PROBE_ISOLATION,
                            "tools": [PROBE_TOOL],
                            "startup_features": {
                                name: actual[name] for name in required
                            },
                            "disabled_servers": sorted(servers - {PROBE_SERVER}),
                            "codex_version": CODEX_VERSION,
                            "inventory": safe_inventory,
                            "applied_config": dict(PROBE_CONFIG),
                            "scope_id": selected["runtime"]["scope_id"],
                            "selection_revision": selected["revision"],
                            "thread_id": thread_id,
                            "attempt_id": str(attempt["id"]),
                            "snapshot_digest": task["pack_digest"],
                        },
                    },
                },
            )

    def require_idle(self, thread_id: str, state: Any) -> None:
        thread = (state or {}).get("thread")
        if (
            not isinstance(thread, dict)
            or not thread_agrees(state, thread_id)
            or (thread.get("status") or {}).get("type") != "idle"
            or thread_id in self.active_turns
        ):
            raise RuntimeError(
                "cannot change stage tools during an active or unknown turn"
            )

    async def record_capability_turn(
        self,
        thread_id: str,
        turn_id: str | None,
        scope: str | None,
        *,
        mounted: list[str] | None = None,
    ) -> None:
        if not scope or not turn_id:
            return
        async with self.runner.stores() as repo, repo.transaction():
            if self.generation and not await self._still_held(repo, lock=True):
                return
            sid = await self.session_for_thread(thread_id, repo, for_update=True)
            if sid:
                await repo.capability_runtime_event(
                    sid,
                    scope,
                    turn_id,
                    started=True,
                    inventory={"thread_id": thread_id, "names": mounted},
                )
                if (thread_id, turn_id) in self.capability_finished:
                    await repo.capability_runtime_event(
                        sid,
                        scope,
                        turn_id,
                        started=False,
                        aborted=self.capability_finished.pop((thread_id, turn_id)),
                    )

    async def prepare_capabilities(
        self,
        thread_id: str,
        *,
        scene: ExecutionScene,
        continuation: str | None = None,
        result_recipient: str | None = None,
    ) -> list[dict[str, Any]]:
        if self.runner.capabilities is None:
            return []
        if scene == ExecutionScene.CONVERSATION:
            async with self.runner.stores() as repo:
                session = await repo.get_session_by_thread(thread_id)
                if (
                    session is not None
                    and not session.get("active_task_id")
                    and not await repo.capability_context_exists(
                        str(session["owner_actor_id"]), str(session["id"])
                    )
                ):
                    return []
        # Check before issuing/rotating a scope. Repeated commands must not revoke
        # the token of an existing turn, even if stage configuration was cached.
        client = await self.ensure_connected()
        state = await client.request(
            "thread/read", {"threadId": thread_id, "includeTurns": False}, timeout=10
        )
        self.require_idle(thread_id, state)
        async with self.runner.stores() as repo:
            session = await repo.get_session_by_thread(thread_id)
            if session is None:
                raise RuntimeError("Capability context has no session")
            previous = self.capability_config.get(thread_id, {}).get(
                "mcp_servers.sunmoon_capabilities", {}
            )
            gateway = (
                previous.get("http_headers", {})
                .get("Authorization", "")
                .removeprefix("Bearer ")
            )
            prepared = await self.runner.capabilities(repo).prepare(
                str(session["owner_actor_id"]),
                str(session["id"]),
                scene=scene,
                previous_gateway=gateway or None,
                result_recipient=result_recipient,
                **({"continuation": continuation} if continuation else {}),
            )
        self.capability_scopes[thread_id] = prepared.get("scope_id", "")
        config = prepared["config"]
        if self.capability_config.get(thread_id) != config:
            self.capability_config[thread_id] = config
            self.search_scopes.pop(thread_id, None)
        return prepared["inputs"]

    @staticmethod
    def reported_model(answer: Any) -> str | None:
        if not isinstance(answer, dict):
            return None
        model = answer.get("model") or (answer.get("thread") or {}).get("model")
        return model if isinstance(model, str) and model else None

    def remember_model(self, thread_id: str, answer: Any) -> str | None:
        """起线、重新装载线的答复里有这条线用的模型。"""
        if model := self.reported_model(answer):
            self.models[thread_id] = model
        return self.models.get(thread_id)

    async def recall_model(
        self, thread_id: str | None, session_id: str, repo: WorkbenchStore
    ) -> None:
        """进程重启过、对面又没再说的时候：从账里找这条线起的时候记下的模型。"""
        if not thread_id or thread_id in self.models:
            return
        started = await repo.list_record_events(
            session_id=session_id, types=("session/thread_started",)
        )
        for event in reversed(started):
            if event["payload"].get("thread_id") == thread_id:
                self.models[thread_id] = str(event["payload"].get("model") or "")
                return
        self.models[thread_id] = ""

    def _turn_waiter(
        self, thread_id: str | None, turn_id: object
    ) -> dict[str, Any] | None:
        if not thread_id or not isinstance(turn_id, str) or not turn_id:
            return None
        return self.turn_waiters.get((thread_id, turn_id))

    async def priced(
        self, method: str, params: dict[str, Any], *, history: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Price only a new notification, using committed receipts under the session lock."""
        if not method.startswith("thread/tokenUsage"):
            return params
        reported = params.get("tokenUsage") or params.get("usage")
        thread_id = thread_id_of(params)
        measured = usage_since_receipts(reported, params.get("turnId"), history)
        if measured is None:
            return None
        previous, usage = measured
        if usage.total == 0:
            # A well-formed, explicitly zero last call is evidence, unlike an
            # absent report or a duplicate nonzero cumulative notification.
            last = reported.get("last") if isinstance(reported, dict) else None
            fields = ("inputTokens", "outputTokens", "totalTokens")
            if (
                isinstance(last, dict)
                and all(type(last.get(k)) is int and last[k] == 0 for k in fields)
                and (waiter := self._turn_waiter(thread_id, params.get("turnId")))
            ):
                waiter["reported"] = True
            return None
        so_far = previous + usage
        model = self.models.get(thread_id or "") or None
        provider = self.provider
        # Reconnects reuse this turn's recorded rate. A gap in the original
        # evidence must not be filled with a later tariff.
        previous_report = next(
            (r for r in history if r.get("turn_id") == params.get("turnId")), None
        )
        if previous_report is None:
            prices = (
                await resolve_prices(self.runner.prices, (provider, model))
                if provider and model
                else PriceList("", "CNY", {})
            )
        else:
            earlier = previous_report.get("price") or {}
            units = earlier.get("per_million")
            rows = {}
            if (
                model
                and units
                and earlier.get("provider") == provider
                and earlier.get("model") == model
            ):
                rows[(provider, model)] = Price(
                    **{k: Decimal(v) for k, v in units.items()},
                    source=earlier["source"],
                    as_of=earlier["as_of"],
                )
            prices = PriceList("", earlier.get("currency", "CNY"), rows)
        price = prices.of(provider, model)
        turn, prior = cost_of(so_far, price), cost_of(previous, price)
        call = turn - prior if turn is not None and prior is not None else None
        return {
            **params,
            "cost": {
                "currency": prices.currency,
                "model": model,
                "priced": price is not None,
                "price": {**price_view(prices, provider, model), "provider": provider},
                "call": None if call is None else str(call),
                "turn": None if turn is None else str(turn),
                "call_tokens": usage.as_json(),
                "turn_tokens": so_far.as_json(),
                "estimated": True,
            },
        }

    def track_turn(self, method: str, params: dict[str, Any]) -> None:
        thread_id = thread_id_of(params)
        turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
        if not thread_id or not turn_id:
            return
        if method == "turn/started":
            self.active_turns[thread_id] = turn_id
            self._remember_turn(thread_id, turn_id)
            self.remember_model(thread_id, params.get("turn"))
        elif method == "turn/completed":
            if self.active_turns.get(thread_id) == turn_id:
                self.active_turns.pop(thread_id, None)
            # Expert turns consume their own usage when run_turn returns.
            key = (thread_id, turn_id)
            if key not in self.turn_waiters:
                self.turn_usage.pop(key, None)

    async def announce(self, thread_id: str, plan: TurnPlan) -> None:
        """情形换了，就往线里插一段说明，再发这一轮。说明进账：模型看到过什么，账里要有。

        派工职责必须先送达。普通环境说明仍可单独重试。
        """
        signature = plan.signature
        if signature is None or self.announced.get(thread_id) == signature:
            return
        assert plan.mode is not None
        note = mode_note(plan.mode, directory=plan.directory)
        if plan.facts:
            note = f"{note}\n\n{plan.facts}"
        public_note = note
        if plan.duty:
            note = f"{note}\n\n[Current duty] {plan.duty}"
        client = await self.ensure_connected()
        injected = True
        unsupported = False
        try:
            await client.request(
                "thread/inject_items",
                {
                    "threadId": thread_id,
                    "items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [{"type": "input_text", "text": note}],
                        }
                    ],
                },
                timeout=30,
            )
        except AppServerError as exc:
            injected = False
            unsupported = exc.error.get("code") == -32601
            log.warning(
                "mode note not injected sandbox=%s thread=%s: %s",
                self.sandbox_id,
                thread_id,
                exc,
            )
        if injected or (unsupported and not plan.duty):
            self.announced[thread_id] = signature
        if plan.session_id is None:
            if plan.duty and not injected:
                raise RoleUnavailable()
            return
        async with self.runner.stores() as repo:
            async with repo.transaction():
                event = await repo.append_event(
                    session_id=plan.session_id,
                    kind="session",
                    event_type="session/mode_announced",
                    payload={
                        "mode": plan.mode,
                        "directory": plan.directory,
                        "injected": injected,
                        "note": public_note,
                    },
                )
            await self.runner.publisher.publish(
                self.runner.publisher.session_channel(plan.session_id), event
            )

        if plan.duty and not injected:
            raise RoleUnavailable()

    def bind_session(self, session: dict[str, Any]) -> str:
        sid, target = str(session["id"]), session["agent_target"]
        if (
            str(session["sandbox_id"]) != self.sandbox_id
            or str(session["owner_actor_id"]) != str(self.sandbox["owner_actor_id"])
            or target not in collaboration_runtime.runtime.targets
            or self.session_targets.setdefault(sid, target) != target
        ):
            raise RuntimeError("Session does not belong to this Agent connection")
        return sid

    async def session_for_thread(
        self, thread_id: str | None, repo: WorkbenchStore, *, for_update: bool = False
    ) -> str | None:
        if not thread_id:
            return None
        # The socket can outlive the binding. Its cache can veto a different
        # recipient, never authorize a late notification or a native request.
        row = await repo.get_session_by_thread(thread_id, for_update=for_update)
        if row is None or row.get("thread_id") != thread_id:
            return None
        sid = self.bind_session(row)
        return sid if self.threads.setdefault(thread_id, sid) == sid else None

    async def _record_identity_conflict(self, params: dict[str, Any]) -> None:
        # A malformed request/notification is not proof that an interrupted
        # turn was text-only. Keep no identifiers or body from the disputed report.
        primary = params.get("threadId")
        if not isinstance(primary, str) or not primary.strip() or len(primary) > 128:
            return
        async with self.runner.stores() as repo, repo.transaction():
            if self.generation and not await self._still_held(repo, lock=True):
                return
            sid = await self.session_for_thread(primary, repo, for_update=True)
            if not sid:
                return
            event = await repo.append_event(
                session_id=sid,
                kind="turn",
                event_type="turn/identity_conflict",
                payload={},
            )
        await self.runner.publisher.publish(
            self.runner.publisher.session_channel(sid), event
        )

    # ---- 通知 → Session 事件 ----
    async def on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "serverRequest/resolved":
            if target_agrees(params) and set(params) <= {"threadId", "requestId"}:
                await self._native_receipt(
                    self.channel_id,
                    thread_id_of(params),
                    params.get("requestId"),
                    resolved=True,
                )
            return
        # Host notifications cannot manufacture a KnowBench dispatch,
        # acceptance, decision or receipt. Reserve turn/* except the native
        # progress events shared with the app-server.
        if (
            method.endswith(_SKIP_SUFFIXES)
            or event_kind(method) == "other"
            or (
                method.startswith("turn/")
                and method
                not in {
                    "turn/started",
                    "turn/completed",
                    "turn/diff/updated",
                    "turn/plan/updated",
                }
            )
        ):
            return
        thread_id = thread_id_of(params)
        if not target_agrees(params):
            await self._record_identity_conflict(params)
            return
        if method in {"turn/started", "turn/completed"}:
            params = with_family(params, self.runner.model_families)
        if not thread_id:
            return
        async with self.runner.stores() as repo:
            async with repo.transaction():
                # After a takeover only an already observed turn can supply late
                # receipts. It must not reopen tools, prompts or an execution scope.
                late = self.generation is not None and not await self._still_held(
                    repo, lock=True
                )
                if late:
                    native_turn = params.get("turnId") or (
                        params.get("turn") or {}
                    ).get("id")
                    if (
                        method
                        not in {
                            "turn/completed",
                            "item/completed",
                            "thread/tokenUsage/updated",
                        }
                        or (thread_id, native_turn) not in self._observed_turns
                    ):
                        return
                # Lock the exact current session before the cursor advisory lock.
                session_id = await self.session_for_thread(
                    thread_id, repo, for_update=True
                )
                if session_id is None:
                    log.debug("notification without session method=%s", method)
                    return
                if method == "item/completed" and not late:
                    item = params.get("item") or {}
                    native_method = {
                        "fileChange": native_approval.FILE,
                        "commandExecution": native_approval.COMMAND,
                        "mcpToolCall": MCP_ELICITATION,
                    }.get(str(item.get("type")))
                    if (
                        native_method
                        and params.get("turnId")
                        and item.get("id")
                        and item.get("status") in ("completed", "declined", "failed")
                    ):
                        await repo.native_operation_result(
                            self.channel_id,
                            session_id,
                            thread_id,
                            params["turnId"],
                            item["id"],
                            native_method,
                            item["status"],
                        )
                if method.startswith("thread/tokenUsage"):
                    turn_id = params.get("turnId")
                    if method != "thread/tokenUsage/updated" or (
                        turn_id is not None
                        and (not isinstance(turn_id, str) or not turn_id)
                    ):
                        return
                    await self.recall_model(thread_id, session_id, repo)
                    history = await repo.usage_history(session_id, thread_id, turn_id)
                    priced = await self.priced(method, params, history=history)
                    if priced is None:
                        return
                    params = priced
                if (
                    not late
                    and self.runner.capabilities is not None
                    and method == "turn/completed"
                ):
                    # Scope revocation updates the selection; append_event below
                    # also writes the session cursor. Match approvals/selection
                    # changes by locking the session before either mutation.
                    turn = params.get("turn") or {}
                    tid = turn.get("id") or params.get("turnId")
                    if tid:
                        aborted = turn.get("status") in ("interrupted", "failed")
                        self.capability_finished[thread_id, tid] = aborted
                        if len(self.capability_finished) > 256:
                            self.capability_finished.pop(
                                next(iter(self.capability_finished))
                            )
                        await repo.capability_runtime_event(
                            session_id, None, tid, started=False, aborted=aborted
                        )
                event = await repo.append_event(
                    session_id=session_id,
                    kind=event_kind(method),
                    event_type=method,
                    payload=native_event_payload(method, params),
                    meter_connection_id=self.sandbox.get("model_credential_id")
                    if method == "thread/tokenUsage/updated"
                    else None,
                )
            if not late:
                self.track_turn(method, params)
            if not late and method == "thread/tokenUsage/updated":
                # A missing id cannot be assigned to whichever turn runs now.
                turn_id = params.get("turnId")
                if turn_id:
                    so_far = Usage.from_json(params["cost"]["turn_tokens"])
                    assert so_far is not None
                    self.turn_usage[thread_id, turn_id] = so_far
                    if waiter := self._turn_waiter(thread_id, turn_id):
                        amount = params["cost"]["turn"]
                        waiter["cost"] = Decimal(amount) if amount is not None else None
            await self.runner.publisher.publish(
                self.runner.publisher.session_channel(session_id), event
            )
        if not late:
            self._feed_turn_waiters(method, params)

    def _feed_turn_waiters(self, method: str, params: dict[str, Any]) -> None:
        turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
        if method in (
            "thread/environment/disconnected",
            "thread/environment/connected",
        ):
            thread_id = thread_id_of(params)
            if thread_id is None:
                return
            for w in self.turn_waiters.values():
                if w.get("thread_id") != thread_id:
                    continue
                if method == "thread/environment/disconnected":
                    w["env_lost"] = True
                    w["error"] = "execution environment disconnected"
                elif w["env_lost"]:
                    # 短断在当前 turn 结束前恢复：让它继续，不把成功的 turn 误判为丢失。
                    w["env_lost"] = False
                    if w["error"] == "execution environment disconnected":
                        w["error"] = None
            return
        w = self._turn_waiter(thread_id_of(params), turn_id)
        if w is None:
            return
        if guard := w.get("probe_guard"):
            if method in ("item/started", "item/completed"):
                guard.observe(params.get("item") or {})
            elif method.startswith("thread/tokenUsage"):
                guard.usage((params.get("cost") or {}).get("turn"))
        if guard := w.get("idle_guard"):
            guard.observe(
                method,
                params.get("item") or {},
                asyncio.get_running_loop().time() - self.waited(w["thread_id"]),
            )
        if method == "error":
            # 0.155.1 的错误通知带 threadId/turnId/error/willRetry。
            # 重试中的错误仍落事件账，但不污染最终成功，也不波及同沙箱的其他会话。
            if not params.get("willRetry"):
                error = params.get("error") or {}
                w["error"] = str(error.get("message") or "turn error")
        elif method == "item/completed":
            item = params.get("item") or {}
            if item.get("type") == "agentMessage" and item.get("text"):
                if "planning_messages" in w:
                    messages = w["planning_messages"]
                    messages[item.get("id") or len(messages)] = item
                elif item.get("phase") != "commentary":
                    w["text"] = item["text"]
            # 这一轮用补丁改到的文件：成稿有没有写出来就看它（0015 §3.3）
            w["files"].extend(changed_paths(item))
            if guard := w.get("planning_guard"):
                guard.observe(item)
            if guard := w.get("lookup_guard"):
                guard.observe(item)
            if guard := w.get("compute_guard"):
                guard.observe(item)
        elif method.startswith("thread/tokenUsage"):
            w["reported"] = True
            if guard := w.get("lookup_guard"):
                guard.usage((params.get("cost") or {}).get("turn"))
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            from app.application.workbench.turn import merge_turn_messages

            items = turn.get("items") or []
            if "planning_messages" in w:
                messages = merge_turn_messages(w["planning_messages"].values(), items)
                w["text"] = htn.turn_answer(messages)
            else:
                for item in merge_turn_messages([], items):
                    if item.get("phase") != "commentary":
                        w["text"] = item["text"]
            w["interrupted"] = turn.get("status") == "interrupted"
            if turn.get("status") not in (None, "completed"):
                error = turn.get("error") or {}
                w["error"] = str(
                    error.get("message")
                    or w.get("error")
                    or f"turn {turn.get('status')}"
                )
            if not w["future"].done():
                w["future"].set_result(True)

    def _forget_turn(self, thread_id: str, turn_id: str) -> None:
        waiter = self.turn_waiters.pop((thread_id, turn_id), None)
        if (
            waiter
            and (binding := waiter.get("attempt_bound")) is not None
            and not binding.done()
        ):
            binding.set_result(False)
        if self.active_turns.get(thread_id) == turn_id:
            self.active_turns.pop(thread_id, None)
        self._end_turn_waits(thread_id, turn_id)

    async def run_turn(
        self,
        thread_id: str,
        text: str,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> TurnResult:  # noqa: ASYNC109
        """TurnDriver：任务运行时在用户的 thread 上发一个 turn 并等它结束。"""
        client = await self.ensure_connected()
        await self.ensure_thread(thread_id)
        plan = await self.runner.turn_plan(
            thread_id=thread_id, scene=ExecutionScene.METHOD
        )
        async with self.runner.stores() as repo:
            required_data = await declared_data_tools(repo, thread_id)
            expected_attempt = await capture_attempt(repo, thread_id)
            session = await repo.get_session_by_thread(thread_id)
            task = (
                await repo.get_task(str(session["active_task_id"]))
                if session and session.get("active_task_id")
                else None
            )
            active = (
                await repo.get_attempt(str(task["active_attempt_id"]))
                if task and task.get("active_attempt_id")
                else None
            )
            planning = bool(active and active["step_id"] == DATA_STEP_ID)
            lookup = bool(task and task["profile_id"] == LOOKUP_PROFILE)
            sealed = bool(task and task["profile_id"] in SEALED_INPUT)
            supplied_directory = bool(
                task
                and (
                    (lookup and str(task.get("profile_version")) in {"5", "6", "7"})
                    or task["profile_id"] == "INCUBATE"
                )
            )
            from app.domain.workbench.formal_execution import is_formal_model
            from app.domain.workbench.formal_model import FormalProbeGuard

            probe = bool(task and is_formal_model(task))
            remaining = None
            if probe:
                assert active is not None
                remaining = Decimal(str(active["budget_allocated"]["amount"]))
            if lookup or sealed:
                assert task is not None
                if lookup and LOOKUP_SECONDS is not None:
                    timeout = (
                        min(timeout, LOOKUP_SECONDS)
                        if timeout is not None
                        else LOOKUP_SECONDS
                    )
                budget = task["budget"]
                if budget.get("limit") is not None:
                    remaining = Decimal(str(budget["limit"])) - Decimal(
                        str(budget["used"])
                    )
            if planning and DATA_PLAN_SECONDS is not None:
                timeout = (
                    min(timeout, DATA_PLAN_SECONDS)
                    if timeout is not None
                    else DATA_PLAN_SECONDS
                )
            if expected_attempt is not None:
                attempt = await repo.get_attempt(expected_attempt[1])
                if attempt["step_id"] == PLAN_STEP:
                    plan.settings.update(
                        environments=[],
                        sandboxPolicy={"type": "readOnly", "networkAccess": False},
                        approvalPolicy="never",
                    )
        assignment = None
        try:
            if task:
                if not active or not (active.get("refs") or {}).get("agent_dispatch"):
                    raise RoleUnavailable()
                assignment = Assignment.model_validate(active["refs"]["agent_dispatch"])
                if assignment.human_role != "not_required":
                    raise RoleUnavailable()
                plan = await plan.assigned(
                    assignment,
                    self.runner.stores,
                    session,
                    probe_task=task if probe else None,
                    linked=self.sandbox,
                )
            await self.announce(thread_id, plan)
            # A data-backed expert reads its confirmed inputs through the declared
            # MCP tools. Native web search cannot supply their pinned fact refs;
            # reopening it after data planning causes fruitless off-source loops.
            # Ordinary chat and experts without data tools retain their settings.
            capability_inputs = []
            prepared_scope = None
            if not supplied_directory:
                capability_inputs = await self.prepare_capabilities(
                    thread_id, scene=ExecutionScene.METHOD
                )
                prepared_scope = self.capability_scopes.get(thread_id)
            if probe:
                await self.configure_formal_probe(
                    thread_id, model=plan.settings["model"]
                )
            else:
                await self.configure_search_scope(
                    thread_id,
                    restricted=planning
                    or lookup
                    or bool(required_data)
                    or supplied_directory,
                    supplied_directory=supplied_directory,
                )
        except RouteWithheld:
            return _unsent_turn()
        except Exception:
            log.warning("stage tool configuration failed thread=%s", thread_id)
            return _unsent_turn(
                "本阶段工具配置未生效，尚未调用模型。请修复运行环境后重试。"
            )
        tool_error = await unavailable_data_tools(client, thread_id, required_data)
        if not task and not tool_error:
            tool_error = "缺少当前任务及 AI 派工，未启动模型。"
        if tool_error:
            return _unsent_turn(tool_error)
        waiter: dict[str, Any] = {
            "thread_id": thread_id,
            "future": asyncio.get_running_loop().create_future(),
            "attempt_bound": asyncio.get_running_loop().create_future()
            if expected_attempt
            else None,
            "text": None,
            **({"planning_messages": {}} if task and htn.active(task) else {}),
            "reported": False,
            "error": None,
            "env_lost": False,
            "interrupted": False,
            "files": [],
            "timed_out": False,
            "planning_guard": DataPlanningGuard() if planning else None,
            "planning_failure": None,
            "planning_stop_unconfirmed": False,
            "lookup_guard": LookupGuard(remaining) if (lookup or sealed) else None,
            "lookup_failure": None,
            "lookup_stop_unconfirmed": False,
            "probe_guard": FormalProbeGuard(remaining)
            if probe and remaining is not None
            else None,
            "compute_guard": ComputeProgressGuard()
            if active
            and not planning
            and not lookup
            and not sealed
            and not probe
            and active["step_id"] != PLAN_STEP
            else None,
            "idle_guard": None,
            "idle_failure": None,
            "idle_stop_unconfirmed": False,
            # 账 183：这一步久无进展时提醒（只提醒、不中断）；提醒记在这件委托这一步下
            "stall_notices": 0,
            "stall_context": {
                "session_id": str(session["id"]),
                "task_id": str(task["id"]),
                "attempt_id": str(active["id"]),
                "step_id": str(active["step_id"]),
            }
            if session and task and active
            else None,
            "tool_failure": None,
            "tool_stop_unconfirmed": False,
            "file_retry_blocked": False,
            "permission_failure": None,
            "permission_stop_unconfirmed": False,
        }
        loop = asyncio.get_running_loop()
        turn_id: str | None = None

        execution_tools = (
            tool_snapshot(self.capability_config.get(thread_id))
            if prepared_scope
            else None
        )

        def register_turn(result):
            nonlocal turn_id
            turn = _start_receipt(result, thread_id)
            if turn is not None:
                turn_id = str(turn["id"])
                if waiter["compute_guard"] is not None:
                    waiter["idle_guard"] = StepProgressGuard(
                        loop.time() - self.waited(thread_id)
                    )
                self.turn_waiters[thread_id, turn_id] = waiter
                self.active_turns[thread_id] = turn_id
                self._remember_turn(thread_id, turn_id)

        # The next turn may select another model on the same connection. Use
        # the requested model for estimates until Codex confirms the actual one.
        if plan.settings.get("model"):
            self.models[thread_id] = plan.settings["model"]
        if expected_attempt:
            from app.application.workbench.commission_control import (
                ScheduleChanged,
                admit_turn,
            )

            try:
                async with self.runner.stores() as repo:
                    if not await admit_turn(
                        repo,
                        expected_attempt,
                        thread_id,
                        assignment=assignment,
                        linked=self.sandbox,
                    ):
                        raise ScheduleChanged()
            except RouteWithheld:
                return _unsent_turn()
        # Register on the reply frame itself: the same socket can already have
        # queued the final text, usage and completion while the caller is asleep.
        try:
            await client.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": [*capability_inputs, {"type": "text", "text": text}],
                    **plan.settings,
                },
                timeout=120,
                on_result=register_turn,
            )
            if not turn_id:
                return TurnResult(
                    turn_id=None,
                    final_text=None,
                    tokens={},
                    error="Turn start requires original receipt verification",
                )
            await self.record_capability_turn(thread_id, turn_id, prepared_scope)
        except BaseException:
            if turn_id:
                self._forget_turn(thread_id, turn_id)
                self.turn_usage.pop((thread_id, turn_id), None)
            raise
        started, waited_before = loop.time(), self.waited(thread_id)
        capability_waiting = False
        try:
            if expected_attempt is not None:
                try:
                    async with self.runner.stores() as repo:
                        bound = await bind_turn(
                            repo,
                            expected_attempt,
                            thread_id,
                            turn_id,
                            execution_tools=execution_tools,
                        )
                except (
                    Exception
                ):  # Retain the actual turn/usage even if persistence failed.
                    log.exception("method turn binding failed thread=%s", thread_id)
                    bound = False
                waiter["attempt_bound"].set_result(bound)
                if not bound:
                    waiter["error"] = "execution changed before turn binding"
                    try:
                        await client.request(
                            "turn/interrupt",
                            {"threadId": thread_id, "turnId": turn_id},
                            timeout=30,
                        )
                    except AppServerError:
                        log.warning(
                            "method turn interrupt unconfirmed thread=%s", thread_id
                        )
            # 这一步的时限不算等人答的时间：专家停下来问人时，钟停着（2026-10-19 K19 第 2 稿：
            # 所有者思考作答的时间算进了 15 分钟，这一步超时判失败，问题还挂着、测试卡死）
            while True:
                if waiter["future"].done():
                    break
                if expected_attempt and self.capability_scopes.get(thread_id):
                    waiting, revoked = await self.method_capability_state(
                        expected_attempt
                    )
                    if revoked:
                        await self._stop_guarded_turn(
                            client,
                            thread_id,
                            turn_id,
                            waiter,
                            "revoked",
                            stage="permission",
                        )
                        break
                    if waiting != capability_waiting:
                        if waiting:
                            self._wait_started(thread_id)
                        else:
                            self._wait_ended(thread_id)
                        capability_waiting = waiting
                if guard := waiter["idle_guard"]:
                    now = loop.time() - self.waited(thread_id)
                    guard.tick(now)
                    await self._notice_stall(waiter, guard, now)
                if (
                    (planning and waiter["planning_guard"].failure)
                    or ((lookup or sealed) and waiter["lookup_guard"].failure)
                    or (waiter["compute_guard"] and waiter["compute_guard"].failure)
                    or (waiter["idle_guard"] and waiter["idle_guard"].failure)
                    or (waiter["probe_guard"] and waiter["probe_guard"].failure)
                ):
                    break
                left = (
                    (timeout if timeout is not None else float("inf"))
                    + (self.waited(thread_id) - waited_before)
                    - (loop.time() - started)
                )
                if left <= 0:
                    raise TimeoutError
                try:
                    await asyncio.wait_for(
                        asyncio.shield(waiter["future"]),
                        min(
                            left,
                            0.25
                            if planning
                            or lookup
                            or sealed
                            or probe
                            or waiter["compute_guard"]
                            else 5.0,
                        ),
                    )
                    break
                except TimeoutError:
                    continue
            if probe and waiter["probe_guard"].failure:
                await self._stop_guarded_turn(
                    client,
                    thread_id,
                    turn_id,
                    waiter,
                    waiter["probe_guard"].failure,
                    stage="tool",
                )
                waiter["error"] = waiter["probe_guard"].failure
            elif planning and waiter["planning_guard"].failure:
                await self._stop_guarded_turn(
                    client,
                    thread_id,
                    turn_id,
                    waiter,
                    waiter["planning_guard"].failure,
                    stage="planning",
                )
            elif (lookup or sealed) and waiter["lookup_guard"].failure:
                await self._stop_guarded_turn(
                    client,
                    thread_id,
                    turn_id,
                    waiter,
                    waiter["lookup_guard"].failure,
                    stage="lookup",
                )
            elif waiter["compute_guard"] and waiter["compute_guard"].failure:
                await self._stop_guarded_turn(
                    client,
                    thread_id,
                    turn_id,
                    waiter,
                    waiter["compute_guard"].failure,
                    stage="tool",
                )
                if waiter["tool_failure"]:
                    waiter["error"] = MISSING_TASK_MESSAGE
            elif waiter["idle_guard"] and waiter["idle_guard"].failure:
                await self._stop_guarded_turn(
                    client,
                    thread_id,
                    turn_id,
                    waiter,
                    waiter["idle_guard"].failure,
                    stage="idle",
                )
            # 真 app-server 的 thread/tokenUsage 可能晚于 turn/completed 到达：留一小段宽限期再撤 waiter
            for _ in range(20):
                if waiter["reported"]:
                    break
                await asyncio.sleep(0.1)
        except TimeoutError:
            waiter["timed_out"] = True
            if probe:
                await self._stop_guarded_turn(
                    client, thread_id, turn_id, waiter, "time_limit", stage="tool"
                )
            elif planning or lookup:
                await self._stop_guarded_turn(
                    client,
                    thread_id,
                    turn_id,
                    waiter,
                    "time_limit",
                    stage="planning" if planning else "lookup",
                )
            elif waiter["idle_guard"]:
                await self._stop_guarded_turn(
                    client, thread_id, turn_id, waiter, "time_limit", stage="idle"
                )
            else:
                waiter["error"] = "turn timed out"
                try:
                    await client.request(
                        "turn/interrupt",
                        {"threadId": thread_id, "turnId": turn_id},
                        timeout=30,
                    )
                except Exception:  # noqa: BLE001
                    pass
        except ConnectionError as exc:
            waiter["error"] = f"connection lost: {exc}"
        finally:
            if capability_waiting:
                self._wait_ended(thread_id)
            self._forget_turn(thread_id, turn_id)
        # 这一轮花的 = 这一轮里每次调用相加。不拿这条线的累计来算
        used = self.turn_usage.pop((thread_id, turn_id), Usage())
        stop = self.user_stops.pop(thread_id, None)
        return TurnResult(
            turn_id=turn_id,
            completion_confirmed=waiter["future"].done()
            or bool(waiter["tool_failure"] and not waiter["tool_stop_unconfirmed"])
            or bool(
                waiter["permission_failure"]
                and not waiter["permission_stop_unconfirmed"]
            ),
            final_text=waiter["text"],
            tokens=used.as_json(),
            usage_known=waiter["reported"],
            error=waiter["error"],
            environment_lost=waiter["env_lost"],
            cost=waiter.get(
                "cost", Decimal(0) if waiter["reported"] and not used.total else None
            ),
            interrupted=waiter["interrupted"] or stop is not None,
            stopped_by_user=stop is not None,
            stop_note=(stop or {}).get("note"),
            files=list(waiter["files"]),
            timed_out=waiter["timed_out"],
            planning_failure=waiter["planning_failure"],
            planning_stop_unconfirmed=waiter["planning_stop_unconfirmed"],
            lookup_failure=waiter["lookup_failure"],
            lookup_stop_unconfirmed=waiter["lookup_stop_unconfirmed"],
            tool_stop_unconfirmed=waiter["tool_stop_unconfirmed"],
            idle_failure=waiter["idle_failure"],
            idle_stop_unconfirmed=waiter["idle_stop_unconfirmed"],
            file_retry_blocked=waiter["file_retry_blocked"],
            permission_failure=waiter["permission_failure"],
            permission_stop_unconfirmed=waiter["permission_stop_unconfirmed"],
            platform_failure=bool(
                waiter["tool_failure"] or waiter["tool_stop_unconfirmed"]
            ),
        )

    async def _stop_guarded_turn(
        self,
        client: AppServerConnection,
        thread_id: str,
        turn_id: str,
        waiter: dict[str, Any],
        reason: str,
        *,
        stage: str,
    ) -> None:
        """Never offer a retry while the preceding provider turn might still run."""
        confirmed = waiter["future"].done()
        if not confirmed:
            try:
                await client.request(
                    "turn/interrupt",
                    {"threadId": thread_id, "turnId": turn_id},
                    timeout=30,
                )
                try:
                    await asyncio.wait_for(asyncio.shield(waiter["future"]), 5)
                    confirmed = True
                except TimeoutError:
                    confirmed = await self.turn_running(thread_id, turn_id) is False
            except Exception:  # noqa: BLE001
                # A completed turn may reject interruption; only live idle
                # metadata (not that error) can still prove it has stopped.
                confirmed = await self.turn_running(thread_id, turn_id) is False
        prefix = {
            "planning": "data_planning",
            "lookup": "expert_lookup",
            "tool": "tool_execution",
            "idle": "step_progress",
            "permission": "method_permission",
        }[stage]
        waiter["error"] = f"{prefix}_{reason}"
        if confirmed:
            waiter[f"{stage}_failure"] = reason
            # Late usage still belongs to the interrupted turn.
            for _ in range(20):
                if waiter["reported"]:
                    break
                await asyncio.sleep(0.1)
        else:
            waiter[f"{stage}_stop_unconfirmed"] = True
            waiter["error"] += ": stop not confirmed; execution requires recovery"

    async def stop_and_confirm(
        self, thread_id: str | None, within: float, *, turn_id: str | None = None
    ) -> tuple[str | None, bool]:
        """接手没人推的委托时：这条线若还有一轮在跑（上一任开的），按那一轮的编号停下它，再读线程确认它停了。

        返回（停的是哪一轮，确认停了没有）。没有在跑的就是（None, True）。读不到线程状态（旧 app-server 不认
        `thread/read`）就是没确认。
        """
        if not thread_id:
            return None, True
        await self.ensure_thread(thread_id, control_only=True)
        if await self.turn_running(thread_id, turn_id) is False:
            self.active_turns.pop(thread_id, None)
            return turn_id, True
        if not turn_id or self.active_turns.get(thread_id) not in (None, turn_id):
            return turn_id, False
        try:
            await self.interrupt(thread_id, turn_id)
        except Exception:  # noqa: BLE001
            # Completion can race the RPC. Require a subsequent idle read.
            pass
        loop = asyncio.get_running_loop()
        deadline = loop.time() + within
        while True:
            running = await self.turn_running(thread_id, turn_id)
            if running is False:
                self.active_turns.pop(thread_id, None)
                return turn_id, True
            if running is None or loop.time() >= deadline:
                return turn_id, False
            await asyncio.sleep(min(2.0, within / 10))

    async def _notice_stall(
        self, waiter: dict[str, Any], guard: StepProgressGuard, now: float
    ) -> None:
        """这一步每满一段（默认 30 分钟）没有可见进展，记一条提醒（账 183）。

        只提醒：不中断这一轮、不停委托、不改状态；有了新进展重新算。记不下来也不影响执行。
        """
        limit = step_progress.STALL_NOTICE_SECONDS
        context = waiter.get("stall_context")
        if limit is None or context is None or guard.failure:
            return
        level = int(guard.stalled_seconds(now) // limit)
        if level == 0:
            waiter["stall_notices"] = 0
            return
        if level <= waiter["stall_notices"]:
            return
        waiter["stall_notices"] = level
        minutes = int(level * limit // 60)
        try:
            async with self.runner.stores() as repo:
                async with repo.transaction():
                    event = await repo.append_event(
                        session_id=context["session_id"],
                        kind="task",
                        event_type="step/stalled",
                        payload={
                            "step_id": context["step_id"],
                            "minutes": minutes,
                            "note": f"这一步已经 {minutes} 分钟没有可见进展。不会自动停下："
                            "可以接着等，也可以在页面上停下这次委托。",
                        },
                        task_id=context["task_id"],
                        attempt_id=context["attempt_id"],
                    )
            await self.runner.publisher.publish(
                self.runner.publisher.session_channel(context["session_id"]), event
            )
        except Exception:  # noqa: BLE001 — 提醒记不下来不影响这一步
            log.warning("stall notice not recorded task=%s", context["task_id"])

    async def turn_running(self, thread_id: str, turn_id: str | None) -> bool | None:
        """Read live metadata: omitted/paginated turns never prove a stop."""
        client = await self.ensure_connected()
        try:
            read = await client.request(
                "thread/read",
                {"threadId": thread_id, "includeTurns": False},
                timeout=30,
            )
        except Exception:  # noqa: BLE001
            return None
        thread = read.get("thread") if isinstance(read, dict) else None
        if not isinstance(thread, dict) or not thread_agrees(read, thread_id):
            return None
        status_object = thread.get("status")
        status = status_object.get("type") if isinstance(status_object, dict) else None
        if status == "idle":
            return False
        if status == "active":
            return True
        return None

    async def interrupt(self, thread_id: str | None, turn_id: str | None) -> str | None:
        """Never infer the target from a mutable thread."""
        if not thread_id or not turn_id:
            return None
        client = await self.ensure_connected()
        await self.ensure_thread(thread_id, control_only=True)
        if self.active_turns.get(thread_id) not in (turn_id, None):
            raise StaleStateVersion("A different turn is running")
        await client.request(
            "turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=30
        )
        return turn_id

    # ---- MCP 询问（elicitation）：Codex 在调 MCP 工具前向客户端要一次确认（user verification）----
    async def _on_elicitation(self, rid: Any, params: dict[str, Any]) -> None:
        """Bound forms require an explicit response to each business choice."""
        client = self.client
        assert client is not None
        mode = params.get("mode")
        from app.domain.workbench.formal_execution import is_formal_model

        async with self.runner.stores() as repo:
            thread_id = thread_id_of(params)
            session = await repo.get_session_by_thread(thread_id) if thread_id else None
            if (
                session
                and session.get("active_task_id")
                and is_formal_model(await repo.get_task(str(session["active_task_id"])))
            ):
                for waiter in self.turn_waiters.values():
                    if waiter["thread_id"] == session.get("thread_id") and waiter.get(
                        "probe_guard"
                    ):
                        waiter["probe_guard"].failure = "unexpected_elicitation"
                await client.respond(rid, {"action": "decline"})
                return
            meta = params.get("_meta")
            if isinstance(meta, dict) and "codex_approval_kind" in meta:
                if (
                    not session
                    or not thread_id
                    or await self.session_for_thread(thread_id, repo)
                    != str(session["id"])
                    or self.active_turns.get(thread_id) != params.get("turnId")
                ):
                    await client.respond(rid, {"action": "decline"})
                    return
                proposal = await self._mcp_proposal(repo, session, params)
                if not proposal:
                    await client.respond(rid, {"action": "decline"})
                    return
                where = await self._where(repo, session)
                summary = native_mcp.subject(proposal, params)
                await self._reply_context(
                    repo, client, session, where, summary, lock=False
                )
            else:
                summary = None
        if summary and session:
            await self._ask_human(
                rid,
                request_id=f"{self.sandbox_id}:{rid}",
                method=MCP_ELICITATION,
                params=params,
                summary=summary,
                session=session,
                where=where,
                category=MCP_TOOL_CALL,
                options=list(native_mcp.OPTIONS),
                after_decline=False,
            )
            return
        log.info("MCP elicitation received sandbox=%s", self.sandbox_id)
        from app.domain.workbench.elicitation import form_questions, form_reply

        schema = params.get("requestedSchema")
        questions = form_questions(schema) if mode == "form" and session else []
        if not questions:
            await client.respond(rid, {"action": "decline"})
            return
        answers = await self._user_answers(rid, {**params, "questions": questions})
        if answers is not None:
            await client.respond(rid, form_reply(schema, answers))

    async def _mcp_proposal(self, repo, session, params, *, lock=False):
        factory = self.runner.capabilities
        return await native_mcp.proposal(
            repo,
            session,
            params,
            lock=lock,
            delegations=factory(repo).resource_delegations if factory else None,
        )

    async def _native_receipt(self, channel_id, thread, rid, *, resolved=False):
        if not thread or type(rid) not in (str, int) or channel_id != self.channel_id:
            return
        async with self.runner.stores() as repo, repo.transaction():
            if (
                resolved
                and self.generation is not None
                and not await self._still_held(repo, lock=True)
            ):
                return
            reply = await repo.native_reply_receipt(
                channel_id, rid, thread=thread, resolved=resolved
            )
            if not reply:
                return
            sid = str(reply["session_id"])
            event = await repo.append_event(
                session_id=sid,
                task_id=_opt_str(reply["task_id"]),
                kind="approval",
                event_type="approval/resolved" if resolved else "approval/sent",
                payload={
                    "approval_id": str(reply["id"]),
                    "interaction_id": _opt_str(reply["interaction_id"]),
                    "threadId": thread,
                    "turnId": reply["turn_id"],
                    "decision": reply["decision"],
                },
            )
        await self.runner.publisher.publish(
            self.runner.publisher.session_channel(sid), event
        )

    async def _native_reply(
        self,
        client,
        rid,
        params,
        result,
        *,
        session,
        where=None,
        summary=None,
        permission_binding=None,
    ):
        if client is not self.client:
            raise ConnectionError("Native request channel changed")
        channel = self.channel_id
        thread = thread_id_of(params)

        async def dispatch():
            # This commit is the dispatch boundary. After it even an uncertain
            # send must not be replayed. No DB lock spans a socket write.
            async with self.runner.stores() as repo, self._channel_transaction(repo):
                if (
                    not thread
                    or client is not self.client
                    or channel != self.channel_id
                    or self.active_turns.get(thread) != params.get("turnId")
                ):
                    raise RuntimeError("Original native turn ended")
                if result.get("decision") == "accept":
                    if summary is None or where is None:
                        raise RuntimeError("Approval basis unavailable")
                    fresh = await self._reply_context(
                        repo, client, session, where, summary, lock=True
                    )
                    if summary["method"] == MCP_ELICITATION and (
                        await self._mcp_proposal(repo, session, params, lock=True)
                        != {"itemId": summary["itemId"], "mcp": summary["mcp"]}
                    ):
                        raise RuntimeError(
                            "MCP tool permission changed before dispatch"
                        )
                    if summary["method"] == native_approval.FILE and summary[
                        "changes"
                    ] != await self._file_proposal(
                        repo, session, summary["method"], params
                    ):
                        raise RuntimeError("Native proposal changed before dispatch")
                    if summary.get("grant_id") and (
                        not fresh
                        or await self._declined(
                            repo, fresh["task_id"], fresh["step_id"]
                        )
                        or await repo.matching_native_grant(
                            str(session["owner_actor_id"]), fresh
                        )
                        != summary["grant_id"]
                    ):
                        raise RuntimeError("Native permission revoked before dispatch")
                if result.get("permissions"):
                    talk = await repo.get_session(str(session["id"]), for_update=True)
                    if (
                        not permission_binding
                        or permission_binding
                        != await self._current_permissions(repo, talk, params)
                    ):
                        raise RuntimeError("Turn permission changed before dispatch")
                if not await repo.native_dispatch(
                    channel, rid, thread, params["turnId"]
                ):
                    raise RuntimeError("Reply already dispatched or request closed")

        wire = result
        if summary and summary["method"] == MCP_ELICITATION:
            wire = (
                {"action": "accept", "content": {}}
                if result.get("decision") == "accept"
                else {"action": "decline"}
            )
        await client.respond(rid, wire, before_reply=dispatch)
        try:
            await self._native_receipt(channel, thread, rid)
        except Exception:  # noqa: BLE001
            # A failure to persist or publish the receipt is not a failed RPC.
            log.exception("Native write receipt unavailable")

    async def _reply_context(self, repo, client, session, where, summary, *, lock):
        """Re-read the original execution and the resources before committing an approval."""
        task = where["task"]
        attempt = None
        if task:
            current = await repo.get_task(str(task["id"]), for_update=lock)
            if (
                current["active_attempt_id"] != task["active_attempt_id"]
                or not current["active_attempt_id"]
                or current.get("cancel_requested_at")
                or (lock and current.get("paused_at"))
                or current["state"] not in ("RUNNING", "QUEUED", "WAITING")
                or current.get("waiting_reason") not in (None, "INPUT", "APPROVAL")
                or any(
                    current.get(k) != task.get(k)
                    for k in (
                        "current_step",
                        "workflow_version",
                        "execution_policy",
                        "accepted_plan_version",
                        "pack_digest",
                        "owner_actor_id",
                    )
                )
            ):
                raise RuntimeError("Native task no longer active")
            task = current
            attempt = await repo.get_attempt(
                str(task["active_attempt_id"]), for_update=lock
            )
            if (
                attempt["task_id"] != task["id"]
                or attempt["status"] != "RUNNING"
                or (attempt.get("refs") or {}).get("permission_revocation")
                or (attempt.get("refs") or {}).get("runtime_turn_id")
                != summary["turnId"]
            ):
                raise RuntimeError("Native attempt no longer active")
        talk = await repo.get_session(str(session["id"]), for_update=lock)
        thread = summary["threadId"]
        if (
            not thread
            or not summary["turnId"]
            or client is not self.client
            or talk.get("archived_at")
            or talk["thread_id"] != thread
            or self.active_turns.get(thread) != summary["turnId"]
            or str(talk["sandbox_id"]) != self.sandbox_id
            or any(
                talk.get(k) != session.get(k)
                for k in (
                    "active_task_id",
                    "wheel",
                    "agent_target",
                    "owner_actor_id",
                    "environment_id",
                    "project_id",
                    "project_root",
                )
            )
        ):
            raise RuntimeError("Native session no longer active")
        if not talk.get("environment_id"):
            return None
        env = await repo.get_environment(
            str(talk["environment_id"]),
            owner_actor_id=str(talk["owner_actor_id"]),
            for_update=lock,
        )
        target = native_approval.digest(
            {
                k: env.get(k)
                for k in (
                    "name",
                    "device_id",
                    "host",
                    "roots",
                    "ceiling",
                    "agent_version",
                    "codex_version",
                )
            }
        )
        if lock and target != summary.get("environment_digest"):
            raise RuntimeError("Native environment changed")
        summary["environment_digest"] = target
        summary["environment_name"] = env["name"]
        return native_approval.task_scope(
            talk, task, attempt, env, summary, where["step"]
        )

    @staticmethod
    async def _declined(repo, task_id, step_id):
        return bool(
            task_id
            and step_id
            and any(
                a["source"] == "user" and a["decision"] in ("decline", "cancel")
                for a in await repo.list_approvals(task_id=task_id, step_id=step_id)
            )
        )

    # ---- 服务端请求：审批与提问，按方向盘和策略路由（approval.md 工具级）----
    @staticmethod
    async def _reject_native(client, rid, method, params):
        options = native_approval.choices(method, params, root=None, environment="")
        if any(o["id"] == "decline" for o in options):
            await client.respond(rid, {"decision": "decline"})
        else:
            await client.respond_error(rid, -32600, "Native action not allowed")

    async def on_server_request(
        self, rid: Any, method: str, params: dict[str, Any]
    ) -> None:
        client = self.client
        assert client is not None
        if not target_agrees(params):
            try:
                await self._record_identity_conflict(params)
            finally:
                await client.respond_error(
                    rid, -32600, "Conflicting native request identity"
                )
            return
        # A native request can immediately follow turn/start on the socket.
        # Opening its interaction changes RUNNING to WAITING, so it must follow
        # the durable binding of this exact expert attempt.
        thread_id = thread_id_of(params)
        turn_id = params.get("turnId")
        waiter = self._turn_waiter(thread_id, turn_id)
        if not waiter and any(
            w.get("attempt_bound") is not None
            and (tid == thread_id or (not thread_id and turn == turn_id))
            for (tid, turn), w in self.turn_waiters.items()
        ):
            await client.respond_error(rid, -32600, "Expert turn identity mismatch")
            return
        if waiter and (binding := waiter.get("attempt_bound")) is not None:
            if (
                thread_id is None
                or waiter["thread_id"] != thread_id
                or not await asyncio.shield(binding)
                or self.client is not client
                or self.active_turns.get(thread_id) != turn_id
            ):
                await client.respond_error(
                    rid, -32600, "Expert turn is no longer active"
                )
                return
        action = NATIVE_REQUESTS.get(method)
        if action and action.interaction == "elicitation":
            await self._on_elicitation(rid, params)
            return
        if action and action.interaction == "question":
            await self._on_user_input(rid, params)
            return
        if not action or action.interaction != "approval":
            await client.respond_error(
                rid, -32601, f"workbench does not handle {method}"
            )
            return
        if action.name == "permissions":
            await self._request_permissions(rid, method, params)
            return
        request_id = f"{self.sandbox_id}:{rid}"
        category, tokens = classify(method, params)
        summary = {
            "method": method,
            "registry_action": action.name,
            "threadId": thread_id,
            "turnId": turn_id,
            "category": category,
            "command": params.get("command"),
            "tokens": list(tokens),
            "cwd": params.get("cwd"),
            "reason": params.get("reason"),
            "itemId": params.get("itemId"),
            "environmentId": params.get("environmentId"),
            "grantRoot": params.get("grantRoot"),
        }
        async with self.runner.stores() as repo:
            session_id = await self.session_for_thread(thread_id_of(params), repo)
            if session_id is None:
                await self._reject_native(client, rid, method, params)
                return
            session = await repo.get_session(session_id)
            from app.domain.workbench.formal_execution import is_formal_model

            if session.get("active_task_id") and is_formal_model(
                await repo.get_task(str(session["active_task_id"]))
            ):
                for waiter in self.turn_waiters.values():
                    if waiter["thread_id"] == session.get("thread_id") and waiter.get(
                        "probe_guard"
                    ):
                        waiter["probe_guard"].failure = "unexpected_native_approval"
                await self._reject_native(client, rid, method, params)
                return
            where = await self._where(repo, session)
            wheel, task, pack, step = (
                where["wheel"],
                where["task"],
                where["pack"],
                where["step"],
            )
            task_id = str(task["id"]) if task else None
            step_id = step.step_id if step else None
            after_decline = await self._declined(repo, task_id, step_id)
            changes = await self._file_proposal(repo, session, method, params)
            options = native_approval.choices(
                method,
                params,
                root=session.get("project_root"),
                environment=self.runner.environment_key,
                changes=changes,
            )
            summary["approval_kind"] = "codex"
            if method == native_approval.FILE:
                summary["changes"] = changes
            # 策略只对「任务运行时驾驶且找得到步骤」有；没有 Task、找不到专家包或步骤：问人
            tier = "ask"
            if wheel == Wheel.runtime and pack is not None and step is not None:
                tier = decide(
                    pack.policy_for(step), category, tokens, after_decline=after_decline
                )
            source = None
            dynamic = task is not None and is_dynamic(task)
            if (
                task is not None
                and dynamic
                and (
                    step is None
                    or (
                        pack is not None
                        and pack.policy_for(step).tier_of(category) == "deny"
                    )
                    or not await self._matches_method_turn(repo, task, params)
                )
            ):
                tier = "deny"
            if requires_file_review(method, params):
                tier = "deny"
                summary["block_code"] = "file_retry_requires_review"
                # Never transfer an earlier turn's rejection to its successor.
                context = (waiter or {}).get("stall_context") or {}
                if (
                    waiter
                    and thread_id
                    and waiter["thread_id"] == thread_id
                    and self.active_turns.get(thread_id) == turn_id
                    and task
                    and task.get("active_attempt_id")
                    and context.get("attempt_id") == str(task["active_attempt_id"])
                ):
                    waiter["file_retry_blocked"] = True
            if tier == "allow" and not any(o["id"] == "accept" for o in options):
                tier = "ask"
            scope = None
            owner = str(session["owner_actor_id"])
            if any(o["id"] == "accept" for o in options) and tier != "deny":
                scope = await self._reply_context(
                    repo, client, session, where, summary, lock=False
                )
                if after_decline:
                    scope = None
            if scope and tier == "ask":
                async with self._channel_transaction(repo):
                    fresh = await self._reply_context(
                        repo, client, session, where, summary, lock=True
                    )
                    if fresh != scope:
                        raise RuntimeError("Native permission scope changed")
                    grant = await repo.matching_native_grant(owner, scope)
                    if grant and not await self._declined(repo, task_id, step_id):
                        tier = "allow"
                        source = "task_grant"
                        summary["grant_id"] = grant
                    else:
                        summary["task_permission"] = scope
            log.info(
                "approval request sandbox=%s wheel=%s step=%s category=%s tier=%s after_decline=%s",
                self.sandbox_id,
                wheel,
                step_id,
                category,
                tier,
                after_decline,
            )
            if tier in ("allow", "deny"):
                decision = "accept" if tier == "allow" else "decline"
                async with self._channel_transaction(repo):
                    if decision == "accept":
                        fresh = await self._reply_context(
                            repo, client, session, where, summary, lock=True
                        )
                        if await self._declined(repo, task_id, step_id):
                            raise RuntimeError(
                                "Native permission requires new approval"
                            )
                        if source == "task_grant" and (
                            not fresh
                            or fresh != scope
                            or await repo.matching_native_grant(owner, fresh)
                            != summary["grant_id"]
                        ):
                            raise RuntimeError("Native permission revoked")
                        if (
                            method == native_approval.FILE
                            and changes
                            != await self._file_proposal(repo, session, method, params)
                        ):
                            raise RuntimeError(
                                "File change no longer matches the proposal"
                            )
                    await repo.log_approval(
                        channel_id=self.channel_id,
                        rpc_id=rid,
                        session_id=session_id,
                        task_id=task_id,
                        request_id=request_id,
                        method=method,
                        summary=summary,
                        decision=decision,
                        source=source or "policy",
                        wheel=wheel,
                        step_id=step_id,
                    )
                    ev = await repo.append_event(
                        session_id=session_id,
                        kind="approval",
                        event_type="approval/policy",
                        payload={
                            "decision": decision,
                            "source": source or "policy",
                            "subject": summary,
                            "step_id": step_id,
                        },
                        task_id=task_id,
                        attempt_id=_opt_str((task or {}).get("active_attempt_id")),
                    )
                await self.runner.publisher.publish(
                    self.runner.publisher.session_channel(session_id), ev
                )
                if not any(o["id"] == decision for o in options):
                    await client.respond_error(
                        rid, -32600, "Native decision unavailable"
                    )
                    return
                await self._native_reply(
                    client,
                    rid,
                    params,
                    {"decision": decision},
                    session=session,
                    where=where,
                    summary=summary,
                )
                return
        await self._ask_human(
            rid,
            request_id=request_id,
            method=method,
            params=params,
            summary=summary,
            session=session,
            where=where,
            category=category,
            options=options,
            after_decline=after_decline,
        )

    @staticmethod
    async def _file_proposal(repo, session, method, params):
        if method != native_approval.FILE or not all(
            isinstance(params.get(k), str) and params.get(k)
            for k in ("itemId", "turnId", "threadId")
        ):
            return None
        rows = await repo.native_change_events(
            str(session["id"]), params["threadId"], params["turnId"], params["itemId"]
        )
        return native_approval.proposals(rows, params, session.get("project_root"))

    async def _current_permissions(self, repo, session, params):
        thread = session.get("thread_id")
        env_id = session.get("environment_id")
        if (
            session.get("kind") != "work"
            or session.get("wheel") != "user"
            or session.get("active_task_id")
            or session.get("archived_at")
            or not thread
            or not params.get("turnId")
            or not params.get("itemId")
            or thread != params.get("threadId")
            or self.active_turns.get(thread) != params["turnId"]
            or not env_id
            or not inside(params.get("cwd"), session.get("project_root"))
            or params.get("environmentId") != self.runner.environment_key
        ):
            return None
        try:
            env = await repo.get_environment(
                str(env_id), owner_actor_id=str(session["owner_actor_id"])
            )
        except NotFound:
            return None
        profile = permission_profile(
            params.get("permissions"), session.get("project_root"), env
        )
        if profile:
            return profile, str(env.get("device_id") or ""), str(env.get("host") or "")
        return None

    async def _request_permissions(self, rid, method, params):
        client = self.client
        assert client is not None
        denied = {"permissions": {}, "scope": "turn"}
        async with self.runner.stores() as repo:
            sid = await self.session_for_thread(thread_id_of(params), repo)
            if not sid:
                await client.respond(rid, denied)
                return
            session = await repo.get_session(sid)
            binding = await self._current_permissions(repo, session, params)
            if not binding:
                waiter = self._turn_waiter(thread_id_of(params), params.get("turnId"))
                if waiter and waiter.get("probe_guard"):
                    waiter["probe_guard"].failure = "unexpected_native_approval"
                async with self._channel_transaction(repo):
                    await repo.log_approval(
                        session_id=sid,
                        task_id=None,
                        request_id=f"{self.sandbox_id}:{rid}",
                        method=method,
                        summary={
                            "registry_action": "permissions",
                            "reason": "outside_current_scope",
                            "itemId": params.get("itemId"),
                            "turnId": params.get("turnId"),
                        },
                        decision="decline",
                        source="policy",
                        interaction_id=None,
                        wheel=session["wheel"],
                        step_id=None,
                    )
                await client.respond(rid, denied)
                return
        profile = binding[0]
        request_id = f"{self.sandbox_id}:{rid}"
        subject = {
            "request_id": request_id,
            "method": method,
            "registry_action": "permissions",
            "category": "permissions",
            "threadId": params["threadId"],
            "turnId": params["turnId"],
            "itemId": params["itemId"],
            "cwd": params["cwd"],
            "environmentId": params["environmentId"],
            "permissions": profile,
            "approval_kind": "codex",
            "reason": params.get("reason"),
        }
        prompt = InteractionPrompt(
            title="Codex 执行许可｜本轮额外权限",
            question=params.get("reason") or "本次请求未提供理由",
            options=[
                {"id": "accept", "label": "仅允许本轮"},
                {"id": "decline", "label": "拒绝"},
            ],
            subject=subject,
        )
        where = {"task": None, "wheel": session["wheel"], "pack": None, "step": None}
        opened, (answer, source) = await self._ask_and_wait(
            request_id,
            params["threadId"],
            params.get("turnId"),
            session=session,
            where=where,
            kind="tool_approval",
            prompt=prompt,
            waiting_reason=WaitingReason.APPROVAL,
        )
        if source == "timeout":
            await self._settle_timeout(session=session, where=where, opened=opened)
        allowed = False
        async with self.runner.stores() as repo:
            async with self._channel_transaction(repo):
                current = await repo.get_session(
                    sid, owner_actor_id=str(session["owner_actor_id"]), for_update=True
                )
                interaction = await repo.get_interaction(opened["interaction_id"])
                if (
                    source == "user"
                    and answer
                    and answer.get("decision") == "accept"
                    and interaction["status"] == "consumed"
                    and str(interaction["responded_by"])
                    == str(session["owner_actor_id"])
                    and (interaction.get("response") or {}).get("decision") == "accept"
                    and interaction["prompt"]["subject"] == prompt.subject
                    and client is self.client
                    and current.get("environment_id") == session.get("environment_id")
                    and current.get("project_root") == session.get("project_root")
                ):
                    allowed = binding == await self._current_permissions(
                        repo, current, params
                    )
                await repo.log_approval(
                    session_id=sid,
                    task_id=None,
                    request_id=request_id,
                    method=method,
                    summary=subject,
                    channel_id=self.channel_id,
                    rpc_id=rid,
                    decision="accept" if allowed else "decline",
                    source=source,
                    interaction_id=opened["interaction_id"],
                    wheel=session["wheel"],
                    step_id=None,
                )
        if source != "connection_lost" and client is self.client:
            await self._native_reply(
                client,
                rid,
                params,
                {"permissions": profile, "scope": "turn"} if allowed else denied,
                session=session,
                permission_binding=binding,
            )

    async def _where(
        self, repo: WorkbenchStore, session: dict[str, Any]
    ) -> dict[str, Any]:
        """这条线现在谁在开、在哪个 Task 的哪一步。"""
        wheel = str(session["wheel"])
        task = pack = step = None
        if wheel == Wheel.runtime and session.get("active_task_id"):
            task = await repo.get_task(str(session["active_task_id"]))
            pack = await display_for_task(repo, task)
            step = pack.step(int(task["current_step"])) if pack else None
            if is_dynamic(task):
                active = task.get("active_attempt_id")
                attempt = await repo.get_attempt(str(active)) if active else None
                if (
                    not attempt
                    or (attempt.get("refs") or {}).get("kind") != "method_step"
                ):
                    step = None  # Planning/data turns are not the next method.
                else:
                    try:
                        view = await execution_for_task(repo, task)
                        assert view is not None
                        step = await active_method_step(repo, task, view)
                    except MethodPlanInvalid:
                        step = None
        return {"wheel": wheel, "task": task, "pack": pack, "step": step}

    async def _matches_method_turn(
        self, repo: WorkbenchStore, task: dict[str, Any], params: dict[str, Any]
    ) -> bool:
        active = task.get("active_attempt_id")
        if not active or not params.get("turnId"):
            return False
        attempt = await repo.get_attempt(str(active))
        return (attempt.get("refs") or {}).get("runtime_turn_id") == params["turnId"]

    async def _ask_and_wait(self, request_id, thread_id, turn_id, **question):
        if request_id in self.pending_approvals:
            raise RuntimeError("A native request with this identity is already pending")
        prompt = question["prompt"]
        binding = native_approval.digest(
            {
                "channel": self.channel_id,
                "generation": self.generation,
                "session": str(question["session"]["id"]),
                "thread": thread_id,
                "turn": turn_id,
                "request": request_id,
                "nonce": str(uuid4()),
            }
        )
        self.pending_bindings[request_id] = binding
        prompt.subject["native_binding"] = binding
        self.pending_approvals[request_id] = asyncio.get_running_loop().create_future()
        if thread_id:
            self.pending_threads[request_id] = (
                thread_id,
                turn_id or self.active_turns.get(thread_id),
            )
            # A reply can arrive as soon as the interaction commits, even
            # while publication is still blocked. Count overlapping asks once.
            self._wait_started(thread_id)
        try:
            opened = await self._open_ask(**question)
            return opened, await self._wait_answer(request_id)
        finally:
            if thread_id:
                self._wait_ended(thread_id)
            self.pending_bindings.pop(request_id, None)
            self.pending_approvals.pop(request_id, None)
            self.pending_threads.pop(request_id, None)
            self.released.discard(request_id)
            self.turn_over.discard(request_id)

    async def _open_ask(
        self,
        *,
        session: dict[str, Any],
        where: dict[str, Any],
        kind: str,
        prompt: InteractionPrompt,
        waiting_reason: WaitingReason,
    ) -> dict[str, Any]:
        """问人只有一条路：开 Interaction。任务运行时驾驶时 Task 同一提交进 WAITING；自驾只开待办。"""
        session_id = str(session["id"])
        task = where["task"]
        digest = (
            native_approval.digest(prompt.model_dump())
            if prompt.subject.get("approval_kind") == "codex"
            else None
        )
        async with self.runner.stores() as repo, self._channel_transaction(repo):
            if task is not None:
                opened = await Ledger(repo).open_interaction(
                    str(task["id"]),
                    kind=kind,
                    prompt=prompt,
                    subject_digest=digest,
                    waiting_reason=waiting_reason,
                    attempt_id=_opt_str(task.get("active_attempt_id")),
                )
                ev = opened["event"]
            else:
                token = secrets.token_urlsafe(32)
                iid = await repo.insert_interaction(
                    session_id=session_id,
                    task_id=None,
                    attempt_id=None,
                    kind=kind,
                    prompt=prompt.model_dump(),
                    subject_digest=digest,
                    token=token,
                    target_state_version=None,
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
                ev = await repo.append_event(
                    session_id=session_id,
                    kind="approval" if kind == "tool_approval" else "interaction",
                    event_type="interaction/opened",
                    payload={
                        "interaction_id": iid,
                        "kind": kind,
                        "token": token,
                        "subject": prompt.subject,
                        "prompt": prompt.model_dump(),
                        **({"subject_digest": digest} if digest else {}),
                    },
                )
                opened = {"interaction_id": iid, "token": token, "event": ev}
        await self.runner.publisher.publish(
            self.runner.publisher.session_channel(session_id), ev
        )
        opened["subject_digest"] = digest
        return opened

    async def _wait_answer(
        self,
        request_id: str,
        timeout: float = 3600,  # noqa: ASYNC109
    ) -> tuple[dict[str, Any] | None, str]:
        """等网页上的答复。等不到按「停下」处理，不按拒绝（approval.md「问人怎么问」第 5 条）。
        委托被取消时这一问被放掉：回 (None, "cancelled")，按「停下」收尾。"""
        fut = self.pending_approvals.get(request_id)
        if fut is None:
            fut = asyncio.get_running_loop().create_future()
            self.pending_approvals[request_id] = fut
        try:
            answer = await asyncio.wait_for(fut, timeout=timeout)
            if request_id in self.turn_over:
                return None, "turn_over"
            if request_id in self.released:
                return None, "cancelled"
            if answer is _CONNECTION_LOST:
                return {"decision": "decline"}, "connection_lost"
            return answer, "user"
        except TimeoutError:
            return None, "timeout"
        finally:
            self.pending_approvals.pop(request_id, None)
            self.released.discard(request_id)
            self.turn_over.discard(request_id)

    async def method_capability_state(
        self, expected: tuple[str, str]
    ) -> tuple[bool, bool]:
        """Read approval wait and durable revocation for this exact active attempt."""
        if getattr(self.runner, "capabilities", None) is not None:
            async with self.runner.stores() as repo:
                await self.runner.capabilities(repo).refresh_method_authority(expected)
        async with self.runner.stores() as repo:
            task = await repo.get_task(expected[0])
            if str(task.get("active_attempt_id")) != expected[1]:
                return False, False
            attempt = await repo.get_attempt(expected[1])
            revoked = bool((attempt.get("refs") or {}).get("permission_revocation"))
            if (
                revoked
                or task["state"] != TaskState.WAITING
                or not task.get("active_interaction_id")
            ):
                return False, revoked
            interaction = await repo.get_interaction(str(task["active_interaction_id"]))
            return bool(
                str(interaction.get("attempt_id")) == expected[1]
                and ((interaction.get("prompt") or {}).get("subject") or {}).get(
                    "capability_call_id"
                )
            ), False

    def _wait_started(self, thread_id: str) -> None:
        if not self._waits_open.get(thread_id):
            self._wait_since[thread_id] = asyncio.get_running_loop().time()
        self._waits_open[thread_id] = self._waits_open.get(thread_id, 0) + 1

    def _wait_ended(self, thread_id: str) -> None:
        self._waits_open[thread_id] = max(0, self._waits_open.get(thread_id, 0) - 1)
        if not self._waits_open[thread_id]:
            since = self._wait_since.pop(thread_id, None)
            if since is not None:
                self._waited[thread_id] = self._waited.get(thread_id, 0.0) + (
                    asyncio.get_running_loop().time() - since
                )

    def waited(self, thread_id: str) -> float:
        """这条线上一共等人答了多久（秒，含正在等的这一段）。"""
        total = self._waited.get(thread_id, 0.0)
        since = self._wait_since.get(thread_id)
        if self._waits_open.get(thread_id) and since is not None:
            total += asyncio.get_running_loop().time() - since
        return total

    def _end_turn_waits(self, thread_id: str, turn_id: str) -> None:
        """那一轮结束了：它里面还挂着的审批与提问放掉（Codex 那边已经不等了）。"""
        for request_id, owner in list(self.pending_threads.items()):
            fut = self.pending_approvals.get(request_id)
            if owner == (thread_id, turn_id) and fut is not None and not fut.done():
                self.turn_over.add(request_id)
                fut.set_result(None)

    def release_waits(self, thread_id: str, turn_id: str) -> int:
        """Only resolve waits belonging to the cancelled attempt."""
        if not thread_id or not turn_id:
            return 0
        n = 0
        for request_id, owner in list(self.pending_threads.items()):
            fut = self.pending_approvals.get(request_id)
            if owner == (thread_id, turn_id) and fut is not None and not fut.done():
                self.released.add(request_id)
                fut.set_result(None)
                n += 1
        return n

    async def _settle_timeout(
        self, *, session: dict[str, Any], where: dict[str, Any], opened: dict[str, Any]
    ) -> None:
        """超时：把待办关掉、Task 从 WAITING 放回，再由停下的那一支收尾。"""
        async with self.runner.stores() as repo:
            if where["task"] is None:
                session_id = str(session["id"])
                async with self._channel_transaction(repo):
                    if not await repo.expire_session_wait(
                        session_id=session_id,
                        interaction_id=opened["interaction_id"],
                        token=opened["token"],
                    ):
                        return
                    event = await repo.append_event(
                        session_id=session_id,
                        kind="interaction",
                        event_type="interaction/expired",
                        payload={
                            "interaction_id": opened["interaction_id"],
                            "reason": "timeout",
                        },
                    )
                await self.runner.publisher.publish(
                    self.runner.publisher.session_channel(session_id), event
                )
                return
            try:
                async with self._channel_transaction(repo):
                    await Ledger(repo).respond_interaction(
                        opened["interaction_id"],
                        token=opened["token"],
                        subject_digest=opened.get("subject_digest"),
                        response={"decision": DECISION_CANCEL, "timeout": True},
                        owner_actor_id=str(session["owner_actor_id"]),
                    )
            except Exception:  # noqa: BLE001
                log.exception(
                    "timeout settle failed interaction=%s", opened["interaction_id"]
                )

    async def _ask_human(
        self,
        rid: Any,
        *,
        request_id: str,
        method: str,
        params: dict[str, Any],
        summary: dict[str, Any],
        session: dict[str, Any],
        where: dict[str, Any],
        category: str,
        options: list[dict[str, Any]],
        after_decline: bool,
    ) -> None:
        client = self.client
        assert client is not None
        session_id = str(session["id"])
        wheel, task, pack, step = (
            where["wheel"],
            where["task"],
            where["pack"],
            where["step"],
        )
        task_id = str(task["id"]) if task else None
        step_id = step.step_id if step else None
        is_file = category.startswith("file_change")
        subject: dict[str, Any] = {
            "request_id": request_id,
            **summary,
            "wheel": wheel,
            "after_decline": after_decline,
            "step": None
            if step is None
            else {
                "step_id": step.step_id,
                "title": step.title,
                "index": int(task["current_step"]) + 1,
            },
            "dependents": dependents(list(pack.workflow), step.step_id)
            if pack and step
            else [],
        }
        prompt = InteractionPrompt(
            title=native_mcp.TITLE
            if method == MCP_ELICITATION
            else "Codex 执行许可｜修改文件"
            if is_file
            else "Codex 执行许可｜执行命令",
            question=summary.get("reason") or "本次请求未提供理由",
            options=options,
            subject=subject,
        )
        opened, (response, source) = await self._ask_and_wait(
            request_id,
            thread_id_of(params),
            params.get("turnId"),
            session=session,
            where=where,
            kind="tool_approval",
            prompt=prompt,
            waiting_reason=WaitingReason.APPROVAL,
        )
        if source == "turn_over":
            if client is self.client:
                await client.respond_error(rid, -32600, "Original native turn ended")
            return
        if response is None:
            if source != "cancelled":
                await self._settle_timeout(session=session, where=where, opened=opened)
            response = {
                "decision": DECISION_DECLINE
                if method == MCP_ELICITATION
                else DECISION_CANCEL
            }
        decision = str(response.get("decision") or DECISION_DECLINE)
        if not any(o["id"] == decision for o in options):
            if source != "connection_lost":
                await client.respond_error(rid, -32600, "Native decision unavailable")
            return
        codex = decision
        note = _note_of(response)
        async with self.runner.stores() as repo:
            async with self._channel_transaction(repo):
                if source == "user":
                    interaction = await repo.get_interaction(opened["interaction_id"])
                    if (
                        interaction["status"] != "consumed"
                        or interaction["response"] != response
                        or interaction["responded_by"] != session["owner_actor_id"]
                        or interaction["subject_digest"] != opened["subject_digest"]
                        or native_approval.digest(interaction["prompt"])
                        != opened["subject_digest"]
                    ):
                        raise RuntimeError("Original answer could not be verified")
                if decision == "accept":
                    fresh = await self._reply_context(
                        repo, client, session, where, summary, lock=True
                    )
                    if response.get("task_permission_digest"):
                        if (
                            not fresh
                            or fresh != summary.get("task_permission")
                            or fresh["digest"] != response["task_permission_digest"]
                            or await self._declined(repo, task_id, step_id)
                        ):
                            raise RuntimeError("Native permission scope changed")
                        await repo.reserve_native_grant(
                            opened["interaction_id"],
                            str(session["owner_actor_id"]),
                            fresh,
                        )
                if (
                    decision == "accept"
                    and is_file
                    and (
                        not summary.get("changes")
                        or summary["changes"]
                        != await self._file_proposal(repo, session, method, params)
                    )
                ):
                    raise RuntimeError("File change no longer matches the proposal")
                await repo.log_approval(
                    session_id=session_id,
                    task_id=task_id,
                    request_id=request_id,
                    method=method,
                    summary={**summary, "note": note} if note else summary,
                    channel_id=self.channel_id,
                    rpc_id=rid,
                    decision=codex,
                    source=source,
                    interaction_id=opened["interaction_id"],
                    wheel=wheel,
                    step_id=step_id,
                )
        thread_id = thread_id_of(params)
        if codex == "cancel" and thread_id:
            # 停下：整轮中断。任务运行时驾驶时这一步按「用户停下」收尾（task_runtime._step_once），不是出错
            self.user_stops[thread_id] = {
                "note": note,
                "source": source,
                "step_id": step_id,
            }
        if source == "connection_lost":
            return
        await self._native_reply(
            client,
            rid,
            params,
            {"decision": codex},
            session=session,
            where=where,
            summary=summary,
        )
        if codex == "decline" and note and thread_id:
            # 「拒绝，并告诉它怎么改」= decline + turn/steer（approval.md「改得不对」）
            await self._steer(client, thread_id, note)

    async def _steer(
        self, client: AppServerConnection, thread_id: str, text: str
    ) -> None:
        try:
            await asyncio.sleep(0.2)
            await client.request(
                "turn/steer",
                {"threadId": thread_id, "input": [{"type": "text", "text": text}]},
                timeout=30,
            )
        except Exception:  # noqa: BLE001
            log.exception("turn/steer failed thread=%s", thread_id)

    # ---- Codex 反过来问用户（request_user_input）：澄清，不是审批（approval.md）----
    async def _on_user_input(self, rid: Any, params: dict[str, Any]) -> None:
        client = self.client
        assert client is not None
        result = await self._user_answers(rid, params)
        if result is not None:
            await client.respond(rid, result)

    async def _user_answers(self, rid: Any, params: dict[str, Any]):
        request_id = f"{self.sandbox_id}:{rid}"
        questions = [
            {
                "id": str(q.get("id") or f"q{i}"),
                "header": str(q.get("header") or ""),
                "question": str(q.get("question") or ""),
                "options": [
                    {
                        "label": str(o.get("label") or ""),
                        "description": str(o.get("description") or ""),
                    }
                    for o in (q.get("options") or [])
                    if isinstance(o, dict)
                ],
                "is_other": bool(q.get("isOther", q.get("is_other", False))),
                "is_secret": bool(q.get("isSecret", q.get("is_secret", False))),
            }
            for i, q in enumerate(params.get("questions") or [])
            if isinstance(q, dict)
        ]
        empty = {"answers": {q["id"]: {"answers": []} for q in questions}}
        async with self.runner.stores() as repo:
            session_id = await self.session_for_thread(thread_id_of(params), repo)
            if session_id is None or not questions:
                return empty
            session = await repo.get_session(session_id)
            from app.domain.workbench.formal_execution import is_formal_model

            if session.get("active_task_id") and is_formal_model(
                await repo.get_task(str(session["active_task_id"]))
            ):
                for waiter in self.turn_waiters.values():
                    if waiter["thread_id"] == session.get("thread_id") and waiter.get(
                        "probe_guard"
                    ):
                        waiter["probe_guard"].failure = "unexpected_question"
                return empty
            where = await self._where(repo, session)
            wheel, task, pack, step = (
                where["wheel"],
                where["task"],
                where["pack"],
                where["step"],
            )
            task_id = str(task["id"]) if task else None
            step_id = step.step_id if step else None
            refuse = None
            if any(q["is_secret"] for q in questions):
                refuse = "secret"
            elif wheel == Wheel.runtime:
                if pack is not None and step is not None:
                    policy = pack.policy_for(step)
                    if policy.questions == "deny":
                        refuse = "policy"
                    else:
                        asked = sum(
                            1
                            for it in await repo.list_interactions(
                                session_id=session_id, status=None
                            )
                            if it["kind"] == "question"
                            and str(it.get("task_id") or "") == (task_id or "")
                            and ((it.get("prompt") or {}).get("subject") or {}).get(
                                "step_id"
                            )
                            == step_id
                        )
                        if asked >= policy.max_questions:
                            refuse = "quota"
            if refuse:
                async with self._channel_transaction(repo):
                    ev = await repo.append_event(
                        session_id=session_id,
                        kind="interaction",
                        event_type="question/refused",
                        payload={
                            "reason": refuse,
                            "questions": [
                                {k: v for k, v in q.items() if k != "options"}
                                for q in questions
                            ],
                            "step_id": step_id,
                        },
                        task_id=task_id,
                    )
                await self.runner.publisher.publish(
                    self.runner.publisher.session_channel(session_id), ev
                )
                return empty
        prompt = InteractionPrompt(
            title="Codex 想问你",
            question=questions[0]["question"]
            if len(questions) == 1
            else f"{len(questions)} 个问题",
            options=[],
            subject={
                "request_id": request_id,
                "questions": questions,
                "wheel": wheel,
                "step_id": step_id,
                "step": None
                if step is None
                else {
                    "step_id": step.step_id,
                    "title": step.title,
                    "index": int(task["current_step"]) + 1,
                },
            },
        )
        thread_id = thread_id_of(params)
        opened, (response, source) = await self._ask_and_wait(
            request_id,
            thread_id,
            params.get("turnId"),
            session=session,
            where=where,
            kind="question",
            prompt=prompt,
            waiting_reason=WaitingReason.INPUT,
        )
        if source == "connection_lost":
            return
        if source == "turn_over":
            return empty
        if response is None:
            if source != "cancelled":
                await self._settle_timeout(session=session, where=where, opened=opened)
            if (
                thread_id
                and params.get("turnId")
                and self.active_turns.get(thread_id) == params["turnId"]
            ):
                self.user_stops[thread_id] = {
                    "note": None,
                    "source": "timeout",
                    "step_id": step_id,
                }
            if thread_id and params.get("turnId") and source != "cancelled":
                try:
                    await self.interrupt(thread_id, params["turnId"])
                except Exception:  # noqa: BLE001
                    log.exception("interrupt after question timeout failed")
            return empty
        answers_in = (
            response.get("answers")
            or (response.get("answer") or {}).get("answers")
            or {}
        )
        answers = {
            q["id"]: {
                "answers": [str(answers_in.get(q["id"]))]
                if answers_in.get(q["id"]) not in (None, "")
                else []
            }
            for q in questions
        }
        async with self.runner.stores() as repo:
            async with self._channel_transaction(repo):
                ev = await repo.append_event(
                    session_id=str(session["id"]),
                    kind="interaction",
                    event_type="question/answered",
                    payload={
                        "interaction_id": opened["interaction_id"],
                        "step_id": step_id,
                        "answers": {
                            q["id"]: (
                                "[secret]"
                                if q["is_secret"]
                                else answers[q["id"]]["answers"]
                            )
                            for q in questions
                        },
                    },
                    task_id=task_id,
                )
        await self.runner.publisher.publish(
            self.runner.publisher.session_channel(str(session["id"])), ev
        )
        return {"answers": answers}

    def resolve_approval(self, request_id: str, response: dict[str, Any] | str) -> bool:
        fut = self.pending_approvals.get(request_id)
        if fut is None or fut.done():
            return False
        if isinstance(response, str):
            response = {"decision": response}
        fut.set_result(response)
        return True


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _note_of(response: dict[str, Any]) -> str | None:
    """用户附在答复上的话（「拒绝，并告诉它怎么改」「停下」可附）。"""
    answer = response.get("answer")
    if isinstance(answer, dict):
        text = answer.get("text") or answer.get("note")
        return str(text).strip() or None if text else None
    if isinstance(answer, str) and answer.strip():
        return answer.strip()
    return None


@dataclass(frozen=True)
class PreparedStart:
    agent: DefaultAgent
    link: SandboxLink
    client: AppServerConnection
    thread_id: str
    inputs: list[dict[str, Any]]
    settings: dict[str, Any]
    scope: str | None
    tools: list[str] | None
    mounted: list[str] | None


class Runner:
    def __init__(
        self,
        stores: WorkbenchStores,
        *,
        connector: AppServerConnector,
        publisher: EventPublisher,
        runner_id: str,
        environment_key: str = "user-pc",
        poll_seconds: float = 1.0,
        records: bool = False,
        prices: PriceSource | None = None,
        model_families: dict[tuple[str, str], str] | None = None,
        deliverables: DeliverableCheck | None = None,
        reader: Any = None,
        fixed_as_plan_owners: frozenset[str] = frozenset(),
        capabilities: Any = None,
        instructions: Any = None,
    ):
        self.model_families = model_families or {}
        self.records = records
        self.capabilities = capabilities
        self.instructions = instructions
        self.instruction_cleanup: asyncio.Task | None = None
        self.script_receipts: asyncio.Task | None = None
        self.approved_actions: asyncio.Task[None] | None = None
        self.next_approval_scan = 0.0
        self.call_receipts: asyncio.Task[None] | None = None
        self.next_receipt_scan = 0.0
        self.fixed_as_plan_owners = fixed_as_plan_owners  # SDD 0050；默认没人
        self.deliverables = deliverables
        # 第四版：数值验收回查事实编号、资料页码（run_reader.RunReader）
        self.reader = reader
        self.prices = prices or PriceList("", "CNY", {})
        self.stores = stores
        self.connector = connector
        self.publisher = publisher
        # A restarted process must not renew or release its predecessor's leases.
        self.runner_id = f"{runner_id[:95]}:{secrets.token_hex(16)}"
        self.environment_key = environment_key
        self.poll_seconds = poll_seconds
        self.links: dict[str, SandboxLink] = {}
        self.driving: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()
        self.turn_lookup: asyncio.Task[None] | None = None
        self.handled = 0
        self.lease_ttl_seconds = max(10, int(poll_seconds * 30))
        self.leased: set[str] = set()
        # 收尾没人推的委托时，停下残留那一轮后等它确认停下的时限（0034）
        self.stop_confirm_seconds = STOP_CONFIRM_SECONDS
        self.reconcile_failures = 0  # 连着出错的对账轮数

    async def link_for(self, sandbox_id: str, repo: WorkbenchStore) -> SandboxLink:
        sandbox = await repo.get_sandbox(sandbox_id)
        link = self.links.get(sandbox_id)
        if link and mount_identity(link.sandbox) != mount_identity(sandbox):
            await self._drop_link(sandbox_id, "sandbox mount changed")
            link = None
        if link is None:
            candidate = SandboxLink(self, sandbox)
            if sandbox.get("model_credential_id"):
                rows = await repo.list_credentials(str(sandbox["owner_actor_id"]))
                mounted = next(
                    (
                        c
                        for c in rows
                        if str(c["id"]) == str(sandbox["model_credential_id"])
                    ),
                    None,
                )
                if mounted and mounted["model_names"]:
                    candidate.provider = mounted["provider"]
                    names = mounted["model_names"]
                    if (
                        candidate.provider != DEFAULT_MODEL.provider
                        or DEFAULT_MODEL.model not in names
                    ):
                        candidate.initial_model = names[0]
            link = self.links.setdefault(sandbox_id, candidate)
        elif link.client is None or not link.client.connected:
            link.sandbox = sandbox
        return link

    async def link_for_session(
        self,
        repo: WorkbenchStore,
        session: dict[str, Any],
        *,
        task_id: str | None = None,
        claim_generation: str | None = None,
    ) -> SandboxLink:
        if task_id:
            assignment, _ = await collaboration_runtime.assignment_for(repo, task_id)
            if assignment and assignment.agent_id is not None:
                raise collaboration_runtime.IdentityNotOpen()
            if assignment and assignment.definition_id != session["agent_target"]:
                raise RuntimeError("Task belongs to another Agent")
        sandbox_id = str(session["sandbox_id"])
        generation = await repo.sandbox_generation(sandbox_id, runner_id=self.runner_id)
        if not generation:
            raise RuntimeError("Runner does not hold the sandbox lease")
        if claim_generation is not None and claim_generation != generation:
            raise ConnectionError("Command belongs to a superseded sandbox lease")
        link = await self.link_for(sandbox_id, repo)
        if link.generation not in (None, generation):
            raise ConnectionError("Previous sandbox channel is no longer current")
        link.generation = generation
        link.bind_session(session)
        return link

    async def run_forever(self) -> None:
        log.info("workbench runner starting id=%s", self.runner_id)
        activity = runner_observation.RunnerObservation(self.stores, self.poll_seconds)
        observation = asyncio.create_task(
            cleanup_observation.watch(self.stores), name="cleanup-observation"
        )
        try:
            while not self._stop.is_set():
                try:
                    n = await self.run_once()
                except Exception:  # noqa: BLE001
                    log.exception("runner iteration failed")
                    activity.completed(successful=False, connections=0)
                    n = 0
                else:
                    activity.completed(
                        successful=not self.reconcile_failures,
                        connections=sum(
                            1
                            for sid, link in self.links.items()
                            if sid in self.leased
                            and link.client
                            and link.client.connected
                        ),
                    )
                if n == 0:
                    try:
                        await asyncio.wait_for(
                            self._stop.wait(), timeout=self.poll_seconds
                        )
                    except TimeoutError:
                        pass
        finally:
            observation.cancel()
            await asyncio.gather(observation, return_exceptions=True)
            try:
                await self._shutdown()
            finally:
                await activity.close()

    async def _shutdown(self) -> None:
        running = list(self.driving.values())
        if self.instruction_cleanup:
            running.append(self.instruction_cleanup)
        if self.call_receipts:
            running.append(self.call_receipts)
        if self.approved_actions:
            running.append(self.approved_actions)
        if self.script_receipts:
            running.append(self.script_receipts)
        if self.turn_lookup:
            running.append(self.turn_lookup)
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        for link in self.links.values():
            if link.client:
                await link.client.close()
        async with self.stores() as repo:
            async with repo.transaction():
                await repo.release_leases(runner_id=self.runner_id)

    def stop(self) -> None:
        self._stop.set()

    async def _drop_link(self, sandbox_id: str, why: str) -> None:
        link = self.links.pop(sandbox_id, None)
        if link is None:
            return
        log.warning("dropping sandbox link sandbox=%s: %s", sandbox_id, why)
        for fut in list(link.pending_approvals.values()):
            if not fut.done():
                fut.set_result(_CONNECTION_LOST)
        if link.client:
            try:
                await link.client.close()
            except Exception:  # noqa: BLE001
                pass

    async def start_channel(self, sandbox_id: str, expected: str | None) -> str:
        async with self.stores() as repo, repo.transaction():
            generation = await repo.sandbox_generation(
                sandbox_id, runner_id=self.runner_id, lock=True
            )
            if not generation or expected not in (None, generation):
                raise ConnectionError("Cannot reconnect a superseded sandbox channel")
            events = await self._expire_approvals(
                repo, sandbox_id, "connection to the sandbox re-established"
            )
        await self._publish_expirations(events)
        return generation

    async def _expire_approvals(
        self, repo: WorkbenchStore, sandbox_id: str, reason: str
    ) -> list:
        """这个沙箱上没答的工具审批作废（app-server 那边的请求已随连接消失，Codex 会重问）。"""
        if self.capabilities is not None:
            await repo.capability_revoke_sandbox(sandbox_id)
        expired = await repo.expire_pending_tool_approvals(
            sandbox_id=sandbox_id, reason=reason
        )
        events = []
        for it in expired:
            ev = await repo.append_event(
                session_id=it["session_id"],
                kind="interaction",
                event_type="interaction/expired",
                payload={
                    "interaction_id": it["id"],
                    "kind": "tool_approval",
                    "reason": "runner_restarted",
                },
                task_id=it["task_id"],
            )
            events.append((it["session_id"], ev))
        return events

    async def _publish_expirations(self, events):
        for session_id, event in events:
            await self.publisher.publish(
                self.publisher.session_channel(session_id), event
            )

    async def _take_over(self, repo: WorkbenchStore, sandbox_id: str) -> list:
        """本进程新拿到一个沙箱（首次、接管、或同名的上一任留下的）：作废它上面没答的工具审批。
        委托有没有人推，由每轮对账管（`_reconcile`）。"""
        expired = await self._expire_approvals(
            repo, sandbox_id, "runner restarted; Codex will ask again"
        )
        log.info("took over sandbox=%s expired_approvals=%d", sandbox_id, len(expired))
        return expired

    def _busy(self, task_id: str) -> bool:
        running = self.driving.get(task_id)
        return running is not None and not running.done()

    async def _reconcile(self) -> list[dict[str, Any]]:
        """每轮对账（0034 §三.2）：库里要有人推、本进程却没在推的委托——还没开工的（受理了没排进项目队列、
        核验中、排队）接着推，不会双跑；在跑的与等着 Codex 那一轮里的请求的，返回给调用方交 `_settle` 收尾
        （不重开）；Codex 里那一轮等过了时限还没确认停下的放开项目；项目里没人占着却有排队的放行。

        每件各用自己的事务、出错只跳过这一件，一件坏了不拖住别的；连着几轮出错记错误日志（监控看日志）。
        单 runner 才成立：多 runner 前要有委托心跳（0034 第五节）。
        """
        failures = 0
        unattended: list[dict[str, Any]] = []
        try:
            async with self.stores() as repo:
                tasks = await repo.unsettled_tasks(sorted(self.leased))
                holds = await repo.expired_turn_holds()
        except Exception:  # noqa: BLE001
            log.exception("reconcile could not read the tasks")
            self._note_reconcile(1)
            return []
        for task in tasks:
            if self._busy(task["id"]):
                continue
            if task["state"] in (TaskState.RUNNING, TaskState.WAITING):
                unattended.append(task)
                continue
            if task["drive_queued"]:
                continue
            try:
                async with self.stores() as repo:
                    async with repo.transaction():
                        await repo.enqueue_command(
                            session_id=task["session_id"],
                            sandbox_id=task["sandbox_id"],
                            kind="task.drive",
                            payload={"task_id": task["id"], "resumed": True},
                        )
            except Exception:  # noqa: BLE001
                failures += 1
                log.exception(
                    "reconcile failed task=%s sandbox=%s",
                    task["id"],
                    task["sandbox_id"],
                )
        for hold in holds:
            try:
                async with self.stores() as repo:
                    if await Ledger(repo).release_turn(hold["id"], expired=True):
                        log.warning(
                            "turn never confirmed stopped task=%s attempt=%s; project released, cost unknown",
                            hold["id"],
                            (hold.get("hold") or {}).get("attempt_id"),
                        )
            except Exception:  # noqa: BLE001
                failures += 1
                log.exception("reconcile failed to release task=%s", hold["id"])
        try:
            async with self.stores() as repo:
                stalled = await repo.projects_with_stalled_queue()
        except Exception:  # noqa: BLE001
            failures += 1
            log.exception("reconcile could not read the project queues")
            stalled = []
        for project_id in stalled:
            try:
                async with self.stores() as repo:
                    await Ledger(repo).start_next_queued(project_id)
            except Exception:  # noqa: BLE001
                failures += 1
                log.exception(
                    "reconcile failed to let in the next of project=%s", project_id
                )
        self._note_reconcile(failures)
        return unattended

    def _note_reconcile(self, failures: int) -> None:
        self.reconcile_failures = self.reconcile_failures + 1 if failures else 0
        if self.reconcile_failures >= RECONCILE_ALERT_ROUNDS:
            log.error(
                "reconcile keeps failing rounds=%d failures_this_round=%d",
                self.reconcile_failures,
                failures,
            )

    async def _settle(self, task: dict[str, Any]) -> None:
        """没人推的委托：先停下 Codex 里可能还在跑的那一轮、再确认它停了，然后收尾（失败，记着取消的收成
        已取消）。确认停了才放行下一位；确认不了先占着项目，最多 TURN_HOLD_SECONDS（0034 §三.1、§三.2）。"""
        task_id = task["id"]
        from app.domain.workbench.formal_execution import (
            is_formal_model,
            uses_host_driver,
        )

        async with self.stores() as repo:
            current = await repo.get_task(task_id)
        if uses_host_driver(current):
            await self._drive_formal(task_id)
            return
        leftover, stopped = None, False
        try:
            async with self.stores() as repo:
                session = await repo.get_session(
                    str(current["session_id"]),
                    owner_actor_id=str(current["owner_actor_id"]),
                )
                if str(session["sandbox_id"]) != str(task["sandbox_id"]):
                    raise RuntimeError("Recovery belongs to another sandbox")
                link = await self.link_for_session(repo, session, task_id=task_id)
                attempt = (
                    await repo.get_attempt(str(task["active_attempt_id"]))
                    if task.get("active_attempt_id")
                    else None
                )
                persisted_turn = ((attempt or {}).get("refs") or {}).get(
                    "runtime_turn_id"
                )
                if (
                    current.get("thread_id") != task.get("thread_id")
                    or session.get("thread_id") != task.get("thread_id")
                    or str(current.get("active_attempt_id"))
                    != str(task.get("active_attempt_id"))
                    or (
                        attempt
                        and (
                            str(attempt["task_id"]) != str(task_id)
                            or str(attempt["session_id"]) != str(current["session_id"])
                            or attempt.get("thread_id") != task.get("thread_id")
                        )
                    )
                ):
                    raise StaleStateVersion("Recovery target changed")
            leftover, stopped = await asyncio.wait_for(
                link.stop_and_confirm(
                    task.get("thread_id"),
                    self.stop_confirm_seconds,
                    turn_id=persisted_turn,
                ),
                timeout=self.stop_confirm_seconds + 30,
            )
        except Exception:  # noqa: BLE001 - 停不下、确认不了也照样收尾，只是先不放行下一位
            log.warning("could not stop the leftover turn task=%s", task_id)
        if is_formal_model(current):
            from app.application.workbench.formal_model_execution import (
                FormalModelExecution,
            )

            await FormalModelExecution(self.stores, None, self.capabilities).recover(
                task_id, stopped=stopped
            )
            return
        try:
            async with self.stores() as repo:
                from app.application.workbench.method_permission_recovery import (
                    recover_revoked_method,
                )

                if self.capabilities is not None and task.get("active_attempt_id"):
                    await self.capabilities(repo).refresh_method_authority(
                        (task_id, str(task["active_attempt_id"]))
                    )
                state = await recover_revoked_method(repo, task, stopped=stopped)
                if state is None:
                    state = await Ledger(repo).settle_unattended(
                        task_id,
                        expected_version=int(task["state_version"]),
                        reason={
                            "error": "the runner driving this task restarted; "
                            "the step did not finish",
                            "attempt_id": task.get("active_attempt_id"),
                            "turn_id": leftover,
                        },
                        stopped=stopped,
                    )
            log.info(
                "task_runtime stopped task=%s state=%s (nobody was driving it; turn=%s stopped=%s)",
                task_id,
                state,
                leftover,
                stopped,
            )
        except Exception:  # noqa: BLE001
            log.exception("could not settle the unattended task=%s", task_id)
        finally:
            self.driving.pop(task_id, None)

    async def _cleanup_instructions(self, sandbox_ids):
        try:
            await self.instructions.reconcile(sandbox_ids)
        except Exception:
            log.exception("could not reconcile instruction execution units")

    async def _call_receipts(self) -> None:
        from app.application.workbench.call_recovery import reconcile_calls
        from app.application.workbench.program_controls import clean_programs

        try:
            await reconcile_calls(self.stores)
        except Exception:
            log.exception("Could not check outstanding call receipts")
        try:
            await clean_programs(self.stores)
        except Exception:
            log.exception("Could not check pending program deletions")
        if self.capabilities is not None:
            from app.application.workbench.program_inbox import cleanup

            try:
                async with self.stores() as repo:
                    await cleanup(self.capabilities(repo))
            except Exception:
                log.exception("Could not check temporary program inputs")

    async def _approved_actions(self) -> None:
        try:
            async with self.stores() as repo:
                await self.capabilities(repo).recover_approved()
        except Exception:
            log.exception("could not recover unclaimed business decisions")

    async def _script_receipts(self) -> None:
        try:
            async with self.stores() as repo:
                await self.capabilities(repo).reconcile_scripts()
        except Exception:
            log.exception("could not reconcile Skill script receipts")

    async def run_once(self) -> int:
        now = asyncio.get_running_loop().time()
        if now >= self.next_receipt_scan and (
            self.call_receipts is None or self.call_receipts.done()
        ):
            self.next_receipt_scan = now + 5
            self.call_receipts = asyncio.create_task(
                self._call_receipts(), name="call-receipts"
            )
        if (
            self.capabilities is not None
            and now >= self.next_approval_scan
            and (self.approved_actions is None or self.approved_actions.done())
        ):
            self.next_approval_scan = now + 5
            self.approved_actions = asyncio.create_task(
                self._approved_actions(), name="approved-actions"
            )
        if self.capabilities is not None and (
            self.script_receipts is None or self.script_receipts.done()
        ):
            self.script_receipts = asyncio.create_task(
                self._script_receipts(), name="skill-script-receipts"
            )
        async with self.stores() as repo:
            async with repo.transaction():
                await repo.requeue_stale_commands()
                kept = set(
                    await repo.renew_leases(
                        runner_id=self.runner_id, ttl_seconds=self.lease_ttl_seconds
                    )
                )
                held = kept | set(
                    await repo.acquire_leases(
                        runner_id=self.runner_id, ttl_seconds=self.lease_ttl_seconds
                    )
                )
                # 本进程新拿到的都要接管，含同名上一任留下的：runner 名字是固定配置，重启后同名，
                # 只看库里的租约会把上一任的当成自己的（2026-10-19 K19 第 1 稿卡死，0034）
                expirations = []
                for sandbox_id in sorted(held - (self.leased & kept)):
                    expirations.extend(await self._take_over(repo, sandbox_id))
                lost = self.leased - kept
                source_tasks = (
                    await repo.active_source_tasks(held)
                    if self.capabilities and held
                    else []
                )
                due = (
                    await repo.waiting_needs(held) if held and self.capabilities else []
                )
                commands = await repo.claim_commands(claimed_by=self.runner_id)
                lookup = None
                if (
                    held
                    and self.connector is not None
                    and (not self.turn_lookup or self.turn_lookup.done())
                ):
                    lookup = await repo.take_turn_lookup(self.runner_id)
            self.leased = held
        if due and self.capabilities:
            for need in due:
                try:
                    async with self.stores() as writer:
                        await operation_needs.schedule(self.capabilities(writer), need)
                except Exception:
                    log.exception("Could not check continuation %s", need.id)
        if lookup:
            self.turn_lookup = asyncio.create_task(
                turn_recovery.recover(self, lookup), name="turn-history"
            )
        await self._publish_expirations(expirations)
        for task_id in source_tasks:
            if not self._busy(task_id):
                self.driving[task_id] = asyncio.create_task(
                    self._drive_formal(task_id), name=f"drive:{task_id}"
                )
        for sandbox_id in lost:
            await self._drop_link(sandbox_id, "lease lost to another runner")
        if (
            self.instructions
            and held
            and (not self.instruction_cleanup or self.instruction_cleanup.done())
        ):
            self.instruction_cleanup = asyncio.create_task(
                self._cleanup_instructions(sorted(held))
            )
        unattended = await self._reconcile()
        for task in unattended:
            if not self._busy(task["id"]):
                self.driving[task["id"]] = asyncio.create_task(
                    self._settle(task), name=f"settle:{task['id']}"
                )
        if not commands:
            return 0

        # A turn/start reply can take longer than the lease. While the poll is
        # busy, retain this batch and other live channels on the same runner.
        generations = {str(cmd["lease_generation"]) for cmd in commands}
        generations.update(
            link.generation
            for sid, link in self.links.items()
            if sid in held and link.generation is not None
        )
        finished = asyncio.Event()
        renewal = asyncio.create_task(
            self._renew_dispatch(sorted(generations), finished),
            name="workbench-dispatch-renewal",
        )
        try:
            await self._dispatch(commands)
        finally:
            finished.set()
            await renewal
        return len(commands)

    async def _renew_dispatch(
        self, generations: list[str], finished: asyncio.Event
    ) -> None:
        # Never reacquire, requeue, start work or publish a successful poll here.
        interval = self.lease_ttl_seconds / 3
        while not finished.is_set():
            try:
                await asyncio.wait_for(finished.wait(), interval)
                return
            except TimeoutError:
                pass
            try:
                async with (
                    asyncio.timeout(interval),
                    self.stores() as repo,
                    repo.transaction(),
                ):
                    renewed = await repo.renew_leases(
                        runner_id=self.runner_id,
                        ttl_seconds=self.lease_ttl_seconds,
                        generations=generations,
                    )
                if not renewed:
                    return
            except Exception:
                # The next attempt only touches still-valid leases. Sends and
                # receipts independently verify the generation at point of use.
                log.warning("workbench dispatch lease renewal failed", exc_info=True)

    async def _dispatch(self, commands: list[dict[str, Any]]) -> None:
        for cmd in commands:
            error: str | None = None
            uncertain = False
            withheld = False
            refusal = "model"
            try:
                async with self.stores() as repo, repo.transaction():
                    try:
                        # Replies stay ready until the exact live question and its
                        # owner control can be checked together in handle().
                        if cmd["kind"] != "approval.respond":
                            await repo.require_dispatch(cmd, begin=True)
                    except StaleStateVersion:
                        if cmd["kind"] not in ("turn.start", "session.start_thread"):
                            raise
                        await repo.defer_unsent_claim(cmd)
                        continue
                await self.handle(cmd)
            except Exception as exc:  # noqa: BLE001
                withheld = (
                    isinstance(
                        exc, (RouteWithheld, operation_needs.ContinuationWithheld)
                    )
                    and cmd["kind"] == "turn.start"
                )
                if isinstance(exc, operation_needs.ContinuationWithheld):
                    refusal = exc.reason
                if not withheld:
                    log.exception(
                        "command failed id=%s kind=%s", cmd["id"], cmd["kind"]
                    )
                    error = f"{type(exc).__name__}: {exc}"[:2000]
                uncertain = cmd["kind"] in (
                    "turn.start",
                    "turn.interrupt",
                ) and not isinstance(exc, WheelHeldByOther)
            async with self.stores() as repo:
                async with repo.transaction():
                    accepted = await repo.finish_command(
                        cmd["id"],
                        claimed_by=cmd["claimed_by"],
                        claimed_at=cmd["claimed_at"],
                        lease_generation=str(cmd["lease_generation"]),
                        error=error,
                        start_withheld=withheld,
                    )
                    if accepted and withheld:
                        if cmd["payload"].get("operation_need"):
                            await repo.block_queued_need(cmd["id"], refusal)
                        ev = await repo.append_event(
                            session_id=cmd["session_id"],
                            kind="turn",
                            event_type="turn/cancelled",
                            payload={
                                "request_id": cmd["payload"]["request_id"],
                                "command_id": cmd["id"],
                                "reason": "continuation_blocked"
                                if cmd["payload"].get("operation_need")
                                else "model_selection_changed",
                            },
                        )
                    elif accepted and error:
                        ev = await repo.append_event(
                            session_id=cmd["session_id"],
                            kind="error",
                            event_type="command/verification_required"
                            if uncertain
                            else "command/failed",
                            payload={
                                "command_id": cmd["id"],
                                "kind": cmd["kind"],
                                "request_id": cmd["payload"].get("request_id"),
                                "error": "dispatch_verification_required"
                                if uncertain
                                else error,
                            },
                        )
                if accepted and (error or withheld):
                    await self.publisher.publish(
                        self.publisher.session_channel(cmd["session_id"]), ev
                    )
            self.handled += 1

    # ---- 命令 ----
    async def handle(self, cmd: dict[str, Any]) -> None:
        try:
            start = await self._handle_until_turn_start(cmd)
        except (RouteWithheld, operation_needs.ContinuationWithheld):
            raise
        except Exception as exc:
            if cmd["kind"] != "turn.start" or not cmd["payload"].get("operation_need"):
                raise
            if isinstance(exc, WheelHeldByOther):
                reason = "control"
            elif isinstance(exc, StaleStateVersion):
                reason = "replaced"
            elif isinstance(exc, (ConnectionError, TimeoutError, AppServerError)):
                reason = "sandbox"
            else:
                log.exception("Continuation not prepared for command %s", cmd["id"])
                reason = "not_loaded"
            raise operation_needs.ContinuationWithheld(reason) from exc
        if start is None:
            return
        # Once turn/start is attempted a lost response always needs the original receipt.
        payload, session_id = cmd["payload"], cmd["session_id"]
        result = await start.agent.start_turn(
            start.client, start.thread_id, payload, start.inputs, start.settings
        )
        turn = _start_receipt(result, start.thread_id)
        if turn is None:
            raise RuntimeError("Turn start requires original receipt verification")
        start.link._remember_turn(start.thread_id, turn["id"])
        async with self.stores() as repo:
            async with repo.transaction():
                current = await repo.get_session(session_id, for_update=True)
                await repo.require_dispatch(cmd)
                ev = await repo.append_event(
                    session_id=session_id,
                    kind="turn",
                    event_type="turn/accepted",
                    payload={
                        "agent_dispatch": start.agent.assignment.record(),
                        "execution_tools": start.tools,
                        "thread_id": start.thread_id,
                        "command_id": cmd["id"],
                        "request_id": payload.get("request_id"),
                        "by": payload.get("by", "user"),
                        "turn": turn,
                    },
                )
                row = await repo.accepted_request(
                    str(current["owner_actor_id"]), payload["request_id"]
                )
                if row and str(row["command_id"]) == cmd["id"]:
                    await SessionService(repo).bind_user_interrupt(current, row)
            await self.publisher.publish(self.publisher.session_channel(session_id), ev)
        await start.link.record_capability_turn(
            start.thread_id, turn["id"], start.scope, mounted=start.mounted
        )

    async def _handle_until_turn_start(
        self, cmd: dict[str, Any]
    ) -> PreparedStart | None:
        kind, payload, session_id = cmd["kind"], cmd["payload"], cmd["session_id"]
        async with self.stores() as repo:
            session = await repo.get_session(session_id)
            collaboration_runtime.reject_identity(payload)
            target = cmd.get("agent_target")
            if (
                not target
                or target != session["agent_target"]
                or str(cmd.get("sandbox_id")) != str(session["sandbox_id"])
            ):
                raise RuntimeError(
                    "Command does not match the session Agent or sandbox"
                )
            collaboration_runtime.runtime.select(target=target)
            agent = (
                collaboration_runtime.runtime.resume_turn(payload, target)
                if kind == "turn.start"
                else None
            )
            if kind in (
                "task.drive",
                "task.reconnect",
                "turn.interrupt",
            ) and payload.get("task_id"):
                from app.domain.workbench.formal_execution import uses_host_driver

                task = await repo.get_task(
                    payload["task_id"], owner_actor_id=str(session["owner_actor_id"])
                )
                if str(task["session_id"]) != str(session_id):
                    raise RuntimeError("Task command belongs to another session")
                if (
                    kind in ("task.drive", "task.reconnect")
                    and TaskState(task["state"]) in TASK_TERMINAL
                ):
                    return
                if kind in ("task.drive", "task.reconnect") and (
                    task.get("paused_at")
                    or task["control_revision"] != payload.get("control_revision")
                ):
                    return
                if kind in ("task.drive", "task.reconnect") and (
                    reason := retirement_code(task)
                ):
                    await Ledger(repo).request_cancel(
                        str(task["id"]),
                        control="runtime",
                        owner_actor_id=str(session["owner_actor_id"]),
                        retired_reason=reason,
                    )
                    return
                if uses_host_driver(task):
                    task_id = str(task["id"])
                    if kind == "task.drive" and not self._busy(task_id):
                        self.driving[task_id] = asyncio.create_task(
                            self._drive_formal(task_id), name=f"drive:{task_id}"
                        )
                    # Formal host work never reconnects or interrupts the ordinary session.
                    return
            if kind == "turn.start" and session["wheel"] != "user":
                raise WheelHeldByOther(
                    f"wheel is held by {session['wheel']}; turn by user refused"
                )
            if kind == "turn.start":
                await repo.require_clear_dispatch(session_id)
                assert agent is not None
                await require_turn_route(repo, session, agent.assignment)
            if kind == "turn.interrupt":
                async with repo.transaction():
                    if not await self._verify_interrupt(repo, cmd):
                        return
            link = await self.link_for_session(
                repo,
                session,
                task_id=payload.get("task_id"),
                claim_generation=str(cmd.get("lease_generation")),
            )
            if kind == "approval.respond":
                pending = link.pending_threads.get(payload["request_id"])
                binding = link.pending_bindings.get(payload["request_id"])
                if (
                    not pending
                    or not binding
                    or binding != payload.get("native_binding")
                    or not payload.get("interaction_id")
                    or not pending[1]
                    or link.active_turns.get(pending[0]) != pending[1]
                ):
                    raise RuntimeError(
                        "Original request is no longer waiting on this channel"
                    )
                if await link.session_for_thread(pending[0], repo) != session_id:
                    raise RuntimeError("Approval belongs to another session")
                original = await repo.get_interaction(payload["interaction_id"])
                subject = original["prompt"]["subject"]
                if (
                    str(original["session_id"]) != session_id
                    or original["status"] != "consumed"
                    or original["responded_by"] != session["owner_actor_id"]
                    or not isinstance(payload.get("response"), dict)
                    or original["response"] != payload["response"]
                    or subject.get("request_id") != payload.get("request_id")
                    or subject.get("native_binding") != binding
                    or original["subject_digest"] != payload.get("subject_digest")
                    or (
                        original["subject_digest"]
                        and native_approval.digest(original["prompt"])
                        != original["subject_digest"]
                    )
                    or (
                        original["attempt_id"]
                        and original["task_id"] != session["active_task_id"]
                    )
                ):
                    raise RuntimeError("Original answer could not be verified")
                async with repo.transaction():
                    if original["task_id"]:
                        current = await repo.get_task(
                            str(original["task_id"]),
                            owner_actor_id=str(session["owner_actor_id"]),
                            for_update=True,
                        )
                        if (
                            current.get("paused_at")
                            or current.get("cancel_requested_at")
                            or current["control_revision"]
                            != payload.get("control_revision")
                            or current.get("active_attempt_id")
                            != original["attempt_id"]
                            or current["state"] not in ("RUNNING", "QUEUED", "WAITING")
                        ):
                            raise StaleStateVersion(
                                "The original reply is no longer dispatchable"
                            )
                    if original.get("expires_at") and original[
                        "expires_at"
                    ] <= datetime.now(UTC):
                        raise StaleStateVersion("The original request has expired")
                    await repo.require_dispatch(cmd, begin=True)
        if kind == "task.reconnect":
            await self._reconnect_task(payload, session, link)
            return
        if kind == "task.drive":
            task_id = payload["task_id"]
            running = self.driving.get(task_id)
            if running and not running.done():
                return
            await self._thread_for_task(task_id, session, link)
            self.driving[task_id] = asyncio.create_task(
                self._drive(task_id, link), name=f"drive:{task_id}"
            )
            return
        if kind == "approval.respond":
            ok = link.resolve_approval(payload["request_id"], payload["response"])
            if not ok:
                raise RuntimeError(
                    "no pending approval for this request (runner restarted or already answered)"
                )
            return
        if kind == "turn.interrupt":
            await self._interrupt(cmd, link)
            return
        if (
            kind == "turn.start"
            and payload.get("operation_need")
            and not session["thread_id"]
        ):
            raise operation_needs.ContinuationWithheld("replaced")
        client = await link.ensure_connected()
        if kind == "session.start_thread" or (
            kind == "turn.start" and session["thread_id"] is None
        ):
            await self._start_thread(link, client, session)
            if kind == "session.start_thread":
                return
            async with self.stores() as repo:
                session = await repo.get_session(session_id)
        if kind == "turn.start":
            assert agent is not None
            continuation = payload.get("operation_need")
            if continuation:
                try:
                    await link.ensure_thread(session["thread_id"])
                except Exception as exc:
                    raise operation_needs.ContinuationWithheld("sandbox") from exc
            else:
                session = await self._ensure_session_thread(link, client, session)
            if session["wheel"] != payload["by"]:
                raise RuntimeError(
                    f"wheel is held by {session['wheel']}; turn by {payload['by']} refused"
                )
            plan = await self.turn_plan(
                session=session, scene=ExecutionScene.CONVERSATION
            )
            plan = await plan.assigned(agent.assignment, self.stores, session)
            await link.announce(session["thread_id"], plan)
            capability_inputs = await link.prepare_capabilities(
                session["thread_id"],
                scene=ExecutionScene.CONVERSATION,
                result_recipient=agent.assignment.result_recipient(),
                **({"continuation": continuation} if continuation else {}),
            )
            prepared_scope = link.capability_scopes.get(session["thread_id"])
            execution_tools = (
                tool_snapshot(link.capability_config.get(session["thread_id"]))
                if prepared_scope
                else None
            )
            await link.configure_search_scope(
                session["thread_id"], restricted=bool(continuation)
            )
            mounted = await mounted_session_tools(
                client, session["thread_id"], execution_tools
            )
            link.models[session["thread_id"]] = plan.settings["model"]
            async with self.stores() as repo, repo.transaction():
                current = await repo.get_session(session_id, for_update=True)
                if (
                    current["wheel"] != "user"
                    or current["thread_id"] != session["thread_id"]
                    or current["state_version"] != session["state_version"]
                ):
                    raise StaleStateVersion("Session changed before dispatch")
                await repo.require_dispatch(cmd, scope=prepared_scope)
                row = await repo.accepted_request(
                    str(current["owner_actor_id"]), payload["request_id"]
                )
                if (
                    not row
                    or str(row["session_id"]) != str(session_id)
                    or str(row["command_id"]) != cmd["id"]
                    or row["session_revision"] != current["state_version"]
                    or row["ack_count"]
                ):
                    raise StaleStateVersion("Start already acknowledged or replaced")
                if row["operation_id"]:
                    await SessionService(repo).bind_user_interrupt(current, row)
                    await repo.withdraw_prepared_start(cmd)
                    await repo.append_event(
                        session_id=session_id,
                        kind="turn",
                        event_type="turn/cancelled",
                        payload={
                            "request_id": row["request_id"],
                            "operation_id": str(row["operation_id"]),
                        },
                    )
                    return
                await require_turn_route(
                    repo, current, agent.assignment, linked=link.sandbox
                )
                if continuation:
                    if not self.capabilities:
                        raise operation_needs.ContinuationWithheld("runtime")
                    await operation_needs.require_prepared(
                        self.capabilities(repo), current, payload, prepared_scope
                    )
                # A plain reply can still be verified if the only optional tool
                # could propose a need. Native history rejects any actual tool item.
                if (
                    (
                        not prepared_scope
                        or execution_tools in ([], [operation_needs.HELPER])
                    )
                    and not continuation
                    and not capability_inputs
                    and session["kind"] in ("chat", "work")
                    and link.sandbox.get("codex_version") == CODEX_VERSION
                ):
                    await repo.bind_native_turn(
                        cmd,
                        turn_recovery.native_binding(
                            current,
                            link.sandbox,
                            payload,
                            agent.assignment.record(),
                            scope=prepared_scope or None,
                            tools=execution_tools,
                        ),
                    )
            return PreparedStart(
                agent=agent,
                link=link,
                client=client,
                thread_id=session["thread_id"],
                inputs=capability_inputs,
                settings=plan.settings,
                scope=prepared_scope,
                tools=execution_tools,
                mounted=mounted,
            )
        raise RuntimeError(f"unknown command kind {kind}")

    async def _verify_interrupt(self, repo: WorkbenchStore, cmd: dict) -> bool:
        payload = cmd["payload"]
        task_id = payload.get("task_id")
        task = await repo.get_task(task_id, for_update=True) if task_id else None
        session = await repo.get_session(cmd["session_id"], for_update=True)
        turn = payload.get("turn_id")
        if (
            not turn
            or not payload.get("operation_id")
            or not session.get("thread_id")
            or session["thread_id"] != payload.get("thread_id")
            or session["state_version"] != payload.get("session_revision")
            or session["wheel"] != "user"
            or session.get("active_task_id")
            or session.get("archived_at")
        ):
            raise StaleStateVersion("Stop target or control changed")
        if task:
            hold = (task["original_input"].get("client_context") or {}).get(
                "turn_open"
            ) or {}
            if not hold:
                return False
            if (
                task["state"] != "CANCELLED"
                or str(task["session_id"]) != cmd["session_id"]
                or str(task["owner_actor_id"]) != str(session["owner_actor_id"])
                or not payload.get("attempt_id")
                or hold.get("attempt_id") != payload["attempt_id"]
            ):
                raise StaleStateVersion("Task stop no longer matches")
            attempt = await repo.get_attempt(payload["attempt_id"])
            if (
                str(attempt["task_id"]) != task_id
                or task.get("thread_id") != payload["thread_id"]
                or attempt.get("thread_id") != payload["thread_id"]
                or (attempt.get("refs") or {}).get("runtime_turn_id") != turn
            ):
                raise StaleStateVersion("Task turn changed")
            from app.application.workbench.commission_control import decisions, snapshot

            history = await decisions(repo, task)
            latest = history[-1] if history else None
            if (
                not latest
                or latest["interrupt_id"] != cmd["id"]
                or latest["attempt_id"] != payload["attempt_id"]
                or latest["request"]["operation_id"] != payload["operation_id"]
                or latest["request"]["action"] != "cancel"
                or latest["request"]["snapshot"] != snapshot(task)
            ):
                raise StaleStateVersion("No matching task cancellation receipt")
            if (
                await repo.task_interrupt_state(
                    cmd["session_id"], str(task["id"]), cmd["id"]
                )
                == "ended"
            ):
                return False
        else:
            owner = str(session["owner_actor_id"])
            row = await repo.accepted_request(owner, payload.get("request_id", ""))
            if (
                not row
                or str(row["session_id"]) != cmd["session_id"]
                or row["ack_count"] != 1
                or row["turn_id"] != turn
                or row["accepted_thread"] != payload["thread_id"]
                or row["accepted_command"] != str(row["command_id"])
                or str(row["operation_id"]) != payload["operation_id"]
                or str(row["interrupt_id"]) != cmd["id"]
                or row["session_revision"] != session["state_version"]
            ):
                raise StaleStateVersion("Stop is not bound to this turn")
            if row["finished"]:
                return False
            await SessionService(repo).assert_user_may_drive(
                cmd["session_id"], owner_actor_id=owner
            )
        await repo.require_dispatch(cmd)
        return True

    async def _interrupt(self, cmd: dict, link: SandboxLink) -> None:
        payload = cmd["payload"]
        session_id = cmd["session_id"]
        thread, turn = payload["thread_id"], payload["turn_id"]
        await link.ensure_thread(thread, control_only=True)
        async with self.stores() as repo, repo.transaction():
            if not await self._verify_interrupt(repo, cmd):
                return
        if link.active_turns.get(thread) not in (None, turn):
            raise StaleStateVersion("Another turn is running")
        stopped = await link.interrupt(thread, turn)
        if stopped and payload.get("task_id"):
            link.release_waits(thread, turn)
        async with self.stores() as repo:
            async with repo.transaction():
                await repo.require_dispatch(cmd)
                ev = await repo.append_event(
                    session_id=session_id,
                    kind="turn",
                    event_type="turn/stop_requested",
                    payload={
                        **payload,
                        "running": stopped is not None,
                        "command_id": cmd["id"],
                    },
                )
            await self.publisher.publish(self.publisher.session_channel(session_id), ev)

    async def turn_plan(
        self,
        *,
        session: dict[str, Any] | None = None,
        thread_id: str | None = None,
        scene: ExecutionScene,
    ) -> TurnPlan:
        """这一轮的执行环境、目录、沙箱策略、审批。每一轮都带全，不靠上一轮留下的。

        同一条线上可以先聊天、再工作、再交给专家；是什么由账里的种类与方向盘定，
        不由页面定（F-PROJ-03）。查不到这条线属于哪段对话时什么都不带，沿用线上原有的。
        """
        async with self.stores() as repo:
            if session is None and thread_id is not None:
                session = await repo.get_session_by_thread(thread_id)
            if session is None:
                return TurnPlan()
            task = (
                await repo.get_task(str(session["active_task_id"]))
                if session.get("active_task_id")
                else None
            )
            from app.domain.workbench.formal_execution import is_formal_model

            if task and is_formal_model(task):
                return TurnPlan(
                    settings={
                        "environments": [],
                        "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                        "approvalPolicy": "never",
                    },
                    mode="chat",
                    directory=None,
                    session_id=str(session["id"]),
                    facts="[workbench] Isolated candidate-method verification. Only the explicitly supplied candidate call is available.",
                )
            if task and (
                task["profile_id"] == LOOKUP_PROFILE
                or task["profile_id"] in SEALED_INPUT
            ):
                # Independent read-only thread: no local machine, project files or memory.
                note = (
                    "[workbench] Use only the supplied question and authorized directory for this match or plan. Do not access project files or execute the proposed work."
                    if task["profile_id"] == LOOKUP_PROFILE
                    else "[workbench] Sealed method incubation turn. Use only the explicitly supplied contract material; do not read project files, user memories, or external data."
                )
                return TurnPlan(
                    settings=turn_settings(
                        "chat",
                        directory=None,
                        environment_key=None,
                        environment_online=False,
                        scene=ExecutionScene.CONVERSATION,
                        approval="never",
                    ),
                    mode="chat",
                    directory=None,
                    session_id=str(session["id"]),
                    facts=note,
                )
            test_round = await repo.is_test_session(str(session["id"]))
            online = True
            if session.get("environment_id") is not None:
                env = await repo.get_environment(str(session["environment_id"]))
                online = link_online(env)
        directory = session.get("project_root")
        facts: dict[str, Any] = {
            "directory": directory,
            "environment_key": self.environment_key if directory else None,
            "environment_online": online,
            "scene": scene,
        }
        kind = session["kind"]
        async with self.stores() as repo:
            remembered = memory_note(
                await repo.list_memories(
                    str(session["owner_actor_id"]), enabled_only=True
                )
            )
            # 这段对话能读用户的数据（0048 第五节）：在 knowbase 登记过会话才说
            chosen = data_session_note(
                await repo.get_session(str(session["id"])), datetime.now(UTC)
            )
        remembered = "\n\n".join(n for n in (remembered, chosen) if n) or None
        return TurnPlan(
            settings=turn_settings(
                kind,
                approval=session.get("native_approval"),
                test_round=test_round,
                **facts,
            ),
            mode=str(mode_of(kind, **facts)),
            directory=directory,
            session_id=str(session["id"]),
            facts=remembered,
        )

    async def _reconnect_task(
        self, payload: dict[str, Any], session: dict[str, Any], link: SandboxLink
    ) -> None:
        """在线心跳不等于执行环境就绪；实际问固定 app-server，再让账房恢复。"""
        task_id = payload["task_id"]
        environment_id = str(session.get("environment_id"))
        if payload.get("environment_id") != environment_id:
            return
        async with self.stores() as repo:
            waiting = await Ledger(repo).environment_wait(
                task_id,
                session_id=str(session["id"]),
                environment_id=environment_id,
                control_revision=payload["control_revision"],
            )
            if waiting is None:
                return
            _, session = waiting
        env_key = self.environment_key
        try:
            client = await link.ensure_connected()
            # environment/knowfeed 会按 Codex 的恢复机制连接，不执行用户命令、不调模型。
            await client.request(
                "environment/info", {"environmentId": env_key}, timeout=10
            )
            status = await client.request(
                "environment/status", {"environmentId": env_key}, timeout=5
            )
        except (AppServerError, ConnectionError, TimeoutError):
            # 下次机器对账再探测；Task 保持 WAITING，避免制造失败的模型重试。
            return
        if not isinstance(status, dict) or status.get("status") != "ready":
            return
        async with self.stores() as repo:
            resumed = await Ledger(repo).resume_environment(
                task_id,
                session_id=str(session["id"]),
                environment_id=environment_id,
                control_revision=payload["control_revision"],
            )
        if resumed:
            log.info("execution environment recovered task=%s", task_id)

    async def _thread_for_task(
        self, task_id: str, session: dict[str, Any], link: SandboxLink
    ) -> None:
        """从专家入口请的专家，对话是新建的，还没有线：先起线，再把线记到委托上。"""
        if session["thread_id"] is None:
            client = await link.ensure_connected()
            await self._start_thread(link, client, session)
        async with self.stores() as repo:
            task = await repo.get_task(task_id)
            if task["thread_id"]:
                return
            session = await repo.get_session(str(session["id"]))
            async with repo.transaction():
                await link._require_held(repo)
                await repo.cas_task(
                    task_id,
                    expected_version=int(task["state_version"]),
                    thread_id=session["thread_id"],
                )

    async def _drive_formal(self, task_id: str) -> None:
        from app.application.workbench.formal_execution import FormalExecution

        try:
            await FormalExecution(
                self.stores, self.capabilities, instructions=self.instructions
            ).drive(task_id)
        except Exception:  # noqa: BLE001
            # Keep the persisted call/approval as authority. The same driver or
            # test deadline can recover it; a model crash handler cannot infer
            # whether an external action ran or replace its uncertain outcome.
            log.exception("formal host drive failed task=%s", task_id)
        finally:
            self.driving.pop(task_id, None)

    async def _drive(self, task_id: str, link: SandboxLink) -> None:
        task_runtime = TaskRuntime(
            self.stores,
            link,
            records=self.records,
            deliverables=self.deliverables,
            reader=self.reader,
            fixed_as_plan_owners=self.fixed_as_plan_owners,
            capabilities=self.capabilities,
        )
        try:
            state = await task_runtime.drive(task_id)
            log.info("task_runtime stopped task=%s state=%s", task_id, state)
        except (StaleStateVersion, InvalidTransition) as exc:
            # 别人（取消、测试超时、对账）已经把委托收了尾，这边写状态撞上了：安静停下（0034 §三.1）
            async with self.stores() as repo:
                task = await repo.get_task(task_id)
            if TaskState(task["state"]) in TASK_TERMINAL:
                log.info(
                    "task_runtime stopped task=%s state=%s (settled elsewhere: %s)",
                    task_id,
                    task["state"],
                    type(exc).__name__,
                )
                async with self.stores() as repo:
                    await Ledger(repo).release_turn(task_id)  # 这边的那一轮已经结束
            else:
                await self._crashed(task_runtime, task_id, exc)
        except Exception as exc:  # noqa: BLE001
            await self._crashed(task_runtime, task_id, exc)
        finally:
            self.driving.pop(task_id, None)

    async def _crashed(
        self, task_runtime: TaskRuntime, task_id: str, exc: Exception
    ) -> None:
        log.exception("task_runtime crashed task=%s", task_id)  # 只在 except 里调
        try:
            await task_runtime.fail_after_crash(
                task_id, f"platform error: {type(exc).__name__}"
            )
        except Exception:  # noqa: BLE001
            log.exception("could not close the crashed task=%s", task_id)

    async def wait_drivers(self, timeout: float = 60) -> None:  # noqa: ASYNC109
        """测试与优雅停机用：等正在驾驶的任务运行时停下。"""
        tasks = list(self.driving.values())
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    async def _ensure_session_thread(
        self, link: SandboxLink, client: AppServerConnection, session: dict[str, Any]
    ) -> dict[str, Any]:
        """发 turn 前保证会话的线程在对面装载着；rollout 丢了就另起一条并换掉会话记的线程号。"""
        thread_id = session["thread_id"]
        try:
            await link.ensure_thread(thread_id)
            return session
        except AppServerError as exc:
            if not thread_gone(exc):
                raise
        log.warning(
            "thread %s gone on sandbox %s; starting a new one",
            thread_id,
            link.sandbox_id,
        )
        await self._start_thread(link, client, session, replaced=thread_id)
        async with self.stores() as repo:
            return await repo.get_session(str(session["id"]))

    async def _start_thread(
        self,
        link: SandboxLink,
        client: AppServerConnection,
        session: dict[str, Any],
        *,
        replaced: str | None = None,
    ) -> None:
        async with self.stores() as repo:
            task = (
                await repo.get_task(str(session["active_task_id"]))
                if session.get("active_task_id")
                else None
            )
            lookup = bool(
                task
                and (
                    task["profile_id"] == LOOKUP_PROFILE
                    or task["profile_id"] in SEALED_INPUT
                )
            )
            from app.domain.workbench.formal_execution import is_formal_model

            probe = bool(task and is_formal_model(task))
        initial_model = link.initial_model
        if task is not None and probe:
            from app.application.workbench.trial_models import probe_approval

            approved = probe_approval(task, session).roles["executor"]
            if approved.provider != link.provider:
                raise RouteWithheld()
            initial_model = approved.model
        if lookup or probe:
            params = thread_settings(
                "chat",
                directory=None,
                environment_key=None,
                approval="never",
                model=initial_model,
            )
        else:
            params = thread_settings(
                session["kind"],
                directory=session.get("project_root"),
                environment_key=self.environment_key
                if session.get("project_root")
                else None,
                approval=session.get("native_approval"),
                model=initial_model,
            )
        params.update(
            modelProvider=link.provider,
            allowProviderModelFallback=False,
        )
        params["config"] = {
            **params.get("config", {}),
            **disabled_mcp_config(),
        }
        try:
            result = await client.request("thread/start", params, timeout=60)
        except AppServerError as exc:
            raise RuntimeError(f"thread/start rejected: {exc}") from exc
        thread_id = ((result or {}).get("thread") or {}).get("id")
        if (
            not isinstance(thread_id, str)
            or not thread_id.strip()
            or not thread_agrees(result, thread_id)
        ):
            raise RuntimeError("thread/start returned no thread id")
        if not thread_route_agrees(
            result, provider=link.provider, initial_model=initial_model
        ):
            raise RoleUnavailable()
        sid = link.bind_session(session)
        if link.threads.get(thread_id, sid) != sid:
            raise RuntimeError("Thread belongs to another session")
        payload: dict[str, Any] = {
            "thread_id": thread_id,
            "environment": self.environment_key if params["environments"] else None,
            "model": link.reported_model(result),
        }
        if replaced:
            payload["replaced_thread_id"] = replaced
        async with self.stores() as repo:
            async with repo.transaction():
                await link._require_held(repo)
                current = await repo.get_session(sid, for_update=True)
                if (
                    current["thread_id"] != session["thread_id"]
                    or current["state_version"] != session["state_version"]
                    or link.bind_session(current) != sid
                ):
                    raise StaleStateVersion("Session changed while starting its thread")
                await repo.set_session_thread(sid, thread_id)
                ev = await repo.append_event(
                    session_id=str(session["id"]),
                    kind="thread",
                    event_type="session/thread_started",
                    payload=payload,
                )
            link.threads[thread_id] = sid
            link.live_threads.add(thread_id)
            link.search_scopes[thread_id] = (False, False)
            link.capability_config[thread_id] = disabled_mcp_config()
            link.remember_model(thread_id, result)
            await self.publisher.publish(
                self.publisher.session_channel(str(session["id"])), ev
            )
