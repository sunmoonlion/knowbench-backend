"""工作台的端口：应用层需要外界做的事。

应用层只认这里的接口；实现在 `app/infrastructure/workbench/`，在 `app/bootstrap/workbench.py` 里接上。
规则见 k8s 仓 `tree-build/SDD/architecture/engineering.md`「工程结构」。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from app.application.ports.connection_store import ConnectionStore
from app.application.ports.formal_registrations import FormalRegistrations
from app.application.ports.operation_requests import OperationRequests
from app.application.ports.program_assistance import ProgramAssistanceStore
from app.application.ports.program_choices import ProgramChoices
from app.application.ports.programs import ProgramStore
from app.application.ports.resource_center import ResourceCenterStore
from app.domain.organization_delivery import Account, Excerpt, Release
from app.domain.workbench.collaboration_rules import CollaborationRules
from app.domain.workbench.commission_budget import CommissionBudget
from app.domain.workbench.connection_credentials import Credential
from app.domain.workbench.engine_observation import EnginePulse, EngineUse, Handshake
from app.domain.workbench.link_operations import Begin
from app.domain.workbench.model_connections import (
    CreateConnection,
    EditConnection,
    Revision,
    State,
)
from app.domain.workbench.operation_labels import Label
from app.domain.workbench.registry_sources import RegisteredSource
from app.domain.workbench.scheduling import ProjectLane
from app.domain.workbench.service_functions import FunctionRevision
from app.domain.workbench.source_licenses import SourceIdentity
from app.domain.workbench.tool_operations import OperationCatalog
from app.domain.workbench.upstream_capacity import Reservation, Upstream
from app.domain.workbench.wording_turn import MaintenanceGrant

NotificationHandler = Callable[[str, dict[str, Any]], Awaitable[None]]
ServerRequestHandler = Callable[[Any, str, dict[str, Any]], Awaitable[None]]


ReadExcerpt = Callable[[Release], Awaitable[Excerpt]]
COMMAND_BATCH = 20


@dataclass(frozen=True)
class ActivityPage:
    limit: int
    before: tuple[datetime, str] | None


class HandshakeRefused(ConnectionError):
    """The peer failed the release check before any work could be delivered."""


class AppServerError(RuntimeError):
    """沙箱里的 app-server 对一次请求答复了错误。"""

    def __init__(self, method: str, error: dict[str, Any]):
        super().__init__(f"{method}: {error.get('message', error)}")
        self.method = method
        self.error = error


class AppServerConnection(Protocol):
    """到一个沙箱的 app-server 的一条连接。"""

    @property
    def connected(self) -> bool: ...

    @property
    def handshake(self) -> Handshake | None: ...

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 60,  # noqa: ASYNC109
        on_result: Callable[[Any], None] | None = None,
    ) -> Any:
        """Run on_result synchronously when the successful reply is read, before the next frame."""
        ...

    async def respond(
        self,
        rid: Any,
        result: dict[str, Any],
        *,
        before_reply: Callable[[], Awaitable[None]] | None = None,
    ) -> None: ...

    async def respond_error(self, rid: Any, code: int, message: str) -> None: ...


class EventPublisher(Protocol):
    """把事件实时推给正在看的页面。推不出去不算错：事件已经在账里，页面重连会补。"""

    def session_channel(self, session_id: str) -> str: ...

    def commands_channel(self) -> str: ...

    async def publish(self, channel: str, payload: dict[str, Any]) -> None: ...


class Cipher(Protocol):
    def encrypt(self, data: bytes, /) -> bytes: ...

    def decrypt(self, token: bytes, /) -> bytes: ...


class RelayAdmin(Protocol):
    """会合点的管理通道。"""

    async def set_tokens(self, user: str, agent: str, sandbox: str) -> None: ...

    async def revoke(self, user: str) -> None: ...

    async def set_public_key(self, pem: str) -> None: ...

    async def revoke_jti(self, jtis: list[str]) -> None: ...

    async def permission_receipts(self, receipts: list[dict[str, str]]) -> None:
        """仅在本机权限报告记账事务提交后确认；不是向代理授予权限。"""
        ...

    async def agents(self) -> dict[str, dict[str, Any]]:
        """现在连着会合点的本地代理：会合点用户名 → {codex, software, since, machine}。

        machine 是代理自己报的 {name, roots, ceiling}；老代理不报，是空字典。
        """
        ...


class SandboxModel(Protocol):
    """新建沙箱时默认用哪个模型。"""

    @property
    def model_provider(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def provider_base_url(self) -> str: ...


class Provisioner(Protocol):
    """沙箱供给器：按用户建、查、删沙箱。"""

    @property
    def config(self) -> SandboxModel: ...

    async def upsert(self, user: str, spec: dict[str, Any]) -> dict[str, Any]: ...

    async def status(self, user: str) -> dict[str, Any]: ...

    async def delete(self, user: str, purge: bool = False) -> dict[str, Any]: ...


class AppServerConnector(Protocol):
    def open(
        self,
        sandbox: Mapping[str, Any],
        *,
        on_notification: NotificationHandler,
        on_server_request: ServerRequestHandler,
        before_send: Callable[[], Awaitable[None]] | None = None,
        history_only: bool = False,
    ) -> AppServerConnection:
        """按沙箱记录里的地址与令牌引用建一条还没接通的连接。令牌引用由实现去解。"""
        ...


class WorkbenchStore(
    OperationRequests,
    ConnectionStore,
    FormalRegistrations,
    ProgramChoices,
    ResourceCenterStore,
    ProgramAssistanceStore,
    ProgramStore,
    Protocol,
):
    default_catalog: OperationCatalog

    async def incubation_function_revisions(
        self, identities: list[SourceIdentity]
    ) -> list[FunctionRevision]: ...
    async def scene_function_revisions(self, bindings: dict, *, scene: str) -> list: ...

    async def active_source_tasks(self, sandbox_ids: set[str]) -> list[str]: ...
    async def resource_decisions(
        self, owner: str, task_id: str, *, operation_id: str | None = None
    ) -> list[dict[str, Any]]: ...
    async def record_resource_decision(
        self,
        owner: str,
        task_id: str,
        *,
        request_digest: str,
        receipt: dict,
        bindings: dict,
    ) -> None: ...
    async def method_authorization(
        self, owner: str, call_id: str, *, lock: bool = False
    ) -> dict[str, Any] | None: ...
    async def save_method_authorization(
        self, owner: str, session_id: str, document: dict[str, Any], *, previous: int
    ) -> None: ...
    async def call_by_key(
        self, owner: str, session_id: str, key: str
    ) -> dict[str, Any] | None: ...
    async def claim_link(self, owner: str, request: Begin) -> None: ...
    async def link_action(self, owner: str, call_id: str) -> dict[str, Any]: ...
    async def control_link(self, call_id: str, revision: int, control: str) -> None: ...
    async def permit_link_step(
        self, call_id: str, step: str, revision: int
    ) -> None: ...
    async def save_link_receipt(
        self, call_id: str, receipt: dict[str, Any]
    ) -> None: ...
    async def record_browser_step(
        self,
        owner: str,
        call_id: UUID,
        generation: int,
        step: int,
        event: str,
        proof: str | None,
    ) -> bool: ...
    async def add_call(self, call: dict[str, Any]) -> dict[str, Any]: ...
    async def update_call(
        self, owner: str, call_id: str, status: str, detail: dict[str, Any]
    ) -> None: ...

    async def capability_context_exists(self, owner: str, session_id: str) -> bool: ...
    async def retain_account_contracts(self, spec, tools) -> None: ...
    def maintenance_grant(self) -> MaintenanceGrant | None: ...
    def public_wording_services(self) -> dict: ...
    async def lock_public_wording(self, spec) -> bool: ...
    async def wording_history(self, owner, account, revision) -> dict: ...
    async def wording_tasks(self, scopes, *, owner=None) -> dict: ...
    async def maintenance_available(self, grant, proof) -> Decimal: ...
    async def label_views(self, owner, references: list) -> dict: ...
    async def save_wording(self, spec, asset, actor, body, source, proof) -> Label: ...
    async def public_mcp_listings(self, specs: list) -> dict: ...
    async def public_operation_page(
        self,
        attempt: UUID,
        basis: str,
        config: str,
        policies: list[dict],
        q: str,
        offset: int,
    ) -> tuple[dict[str, int], list[tuple[dict, Any]]]: ...
    async def staged_operations(self, attempt: UUID) -> list[dict] | None: ...
    async def mcp_account_links(
        self, owner: str, services: list[str]
    ) -> list[dict]: ...

    async def personal_mcp_services(
        self, owner: str, *, lock: bool = False, service_id: UUID | None = None
    ) -> dict: ...
    async def capability_assets(
        self,
        owner: str,
        *,
        lock: bool = False,
        current_only: bool = False,
        asset_ids: Sequence[str] | None = None,
        connections_only: bool = False,
    ) -> list[dict[str, Any]]: ...
    async def capability_asset(
        self, owner: str, asset_id: str, *, lock: bool = False
    ) -> dict[str, Any]: ...
    async def skill_references(self, owner: str, installation: str) -> dict: ...
    async def skill_calls(
        self,
        owner: str,
        installation: str,
        ids: list[str] | None = None,
        *,
        active_attempts: tuple[UUID, ...] = (),
    ) -> list[dict]: ...
    async def skill_decision(self, owner: str, operation: UUID) -> Mapping | None: ...
    async def change_skill_status(
        self, owner: str, installation: str, previous: str, status: str
    ) -> set[str]: ...
    async def claim_skill_source(self) -> list[dict[str, Any]]: ...
    async def finish_skill_check(
        self,
        row: dict[str, Any],
        *,
        issue: str | None = None,
        commit: str | None = None,
        digest: str | None = None,
    ) -> bool: ...
    async def skill_write_lock(self, owner: str) -> None: ...
    async def skill_editions(
        self, owner: str, asset_id: str | None = None, *, lock: bool = False
    ) -> list[dict]: ...
    async def register_skill_version(
        self,
        owner: str,
        asset_id: str,
        installation: str | None = None,
        url: str | None = None,
    ) -> None: ...
    async def decide_skill(
        self,
        owner: str,
        current: dict,
        asset_id: str,
        operation: UUID,
        action: str,
        proof: str,
        evidence: dict,
    ) -> int: ...
    async def program_options(self, owner: str) -> Sequence[Mapping]: ...
    async def direct_registrations(
        self, owner: str, *, source_ids: list[str] | None = None
    ) -> Sequence[Mapping]: ...
    async def skill_import(
        self, owner: str, preview_id: UUID, *, lock: bool = False
    ) -> Mapping | None: ...
    async def skill_suggestion(
        self,
        owner: str,
        preview_id: UUID | None,
        *,
        operation: UUID | None = None,
        basis: str | None = None,
        before: UUID | None = None,
    ) -> dict[str, Any] | None: ...
    async def stage_skill_import(
        self, owner: str, preview_id: UUID, source_digest: str | None, data: dict | None
    ) -> Mapping | None: ...
    async def skill_import_receipt(
        self, owner: str, operation_id: UUID
    ) -> Mapping | None: ...
    async def finish_skill_import(
        self,
        owner: str,
        preview_id: UUID,
        operation_id: UUID,
        confirmation: str,
        asset_id: str,
    ) -> None: ...
    async def instruction_read_scope(
        self, owner: str, session_id: str, read_id: UUID
    ) -> str | None: ...
    async def instruction_read(
        self,
        owner: str,
        session_id: str,
        scope: str,
        turn: str,
        skill: str,
        revision: int,
        digest: str,
    ) -> str | None: ...

    async def skill_file(self, owner: str, asset_id: str, path: str) -> bytes: ...
    async def skill_package_files(
        self, owner: str, asset_id: str
    ) -> dict[str, bytes]: ...
    async def capability_insert(
        self,
        asset: dict[str, Any],
        *,
        resources: dict[str, bytes] | None = None,
        credential: Credential | None = None,
    ) -> dict[str, Any]: ...
    async def capability_update(
        self,
        owner: str,
        asset_id: str,
        revision: int,
        *,
        status: str,
        detail: dict[str, Any],
        credential: Credential | None = None,
    ) -> dict[str, Any]: ...
    async def connection_defaults(self, owner: str) -> dict[str, dict]: ...
    async def clear_connection_defaults(
        self, owner: str, asset: dict, reason: str
    ) -> None: ...
    async def lock_default_request(
        self, owner, operation, fingerprint
    ) -> dict | None: ...
    async def save_connection_defaults(
        self, owner, asset, revision, reason, choices, *, request=None, fingerprint=None
    ) -> dict: ...
    async def reserve_upstream(
        self, owner: str, call_id: str, upstream: Upstream
    ) -> Reservation: ...
    async def release_upstream(self, owner: str, call_id: str) -> None: ...
    async def pending_dispatches(self) -> list[dict[str, Any]]: ...
    async def finish_platform_call(
        self, owner: str, call: dict, result: dict, status: str
    ) -> None: ...
    async def update_call_status(
        self, owner: str, parent_id: str, child_id: str, status: str
    ) -> None: ...
    async def due_call_scopes(self) -> list[dict[str, Any]]: ...
    async def recover_calls(self, owner: str, session_id: str) -> None: ...
    async def capability_selection(
        self, owner: str, session_id: str, *, lock: bool = False
    ) -> dict[str, Any]: ...
    async def capability_save_selection(
        self, owner: str, session_id: str, revision: int, detail: dict[str, Any]
    ) -> dict[str, Any]: ...
    async def thread_context_report(
        self, owner: str, session_id: str, thread_id: str
    ) -> dict[str, Any] | None: ...

    async def capability_runtime(
        self, owner: str, session_id: str, runtime: dict[str, Any]
    ) -> None: ...
    async def capability_runtime_by_session(
        self, session_id: str
    ) -> dict[str, Any] | None: ...
    async def capability_runtime_event(
        self,
        session_id: str,
        scope: str | None,
        turn_id: str,
        *,
        started: bool,
        aborted: bool = False,
        inventory: dict[str, Any] | None = None,
    ) -> None: ...
    async def turn_operation_records(
        self, owner: str, session_id: str, thread: str, turn: str, generation: str
    ) -> list[dict[str, Any]]: ...
    async def capability_revoke_sandbox(self, sandbox_id: str) -> None: ...
    async def capability_calls(
        self, owner: str, session_id: str, call_id: str | None = None
    ) -> list[dict[str, Any]]: ...
    async def grant_call_read_scope(
        self, owner: str, call_id: str, key: str, expires: datetime
    ) -> None: ...
    async def active_call_read_scope(
        self,
        owner: str,
        session_id: str,
        key: str,
        resources: list[dict],
        *,
        origin: str | None = None,
    ) -> str | None: ...
    async def read_approval_impact(
        self, owner: str, grant: dict
    ) -> dict[str, Any] | None: ...
    async def withdraw_read_approval(
        self, owner: str, grant: dict, operation_id: str
    ) -> bool: ...
    async def capability_call(
        self, owner: str, call_id: str, *, lock: bool = False
    ) -> dict[str, Any]: ...

    """工作台的账：环境、沙箱、会话、事件、命令、委托、待办、交回物、偏好、凭据。

    一个实例对应一次工作单元。状态改动是比较并交换；业务上合不合法不在这里判断。
    """

    def transaction(
        self, *, independent: bool = False
    ) -> AbstractAsyncContextManager[None]:
        """最外层退出时提交，出错时回滚。independent 要求进入时无外层事务块。"""
        ...

    async def record_runner_poll(
        self,
        instance: UUID,
        *,
        definition: str | None,
        version: str | None,
        successful: bool,
        engine: EnginePulse,
        valid_seconds: int,
    ) -> None: ...

    async def forget_runner(self, instance: UUID) -> None: ...

    async def platform_activity(
        self, definition: str | None, version: str | None
    ) -> dict[str, Any]: ...

    async def cleanup_backlog(self) -> dict[str, dict[str, int]]: ...

    async def commit(self) -> None:
        """把这个工作单元里到目前为止的改动提交。"""
        ...

    async def flush(self) -> None:
        """把改动送到数据库但不提交：让同一个工作单元里后面的读看得到前面的写。"""
        ...

    async def register_environment(
        self,
        *,
        owner_actor_id: str,
        name: str,
        agent_version: str | None,
        codex_version: str | None,
        roots: list[str],
        ceiling: dict,
    ) -> str: ...

    async def list_environments(
        self, *, owner_actor_id: str
    ) -> list[dict[str, Any]]: ...

    async def get_environment(
        self,
        environment_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]: ...

    async def remove_environment(
        self, environment_id: str, *, owner_actor_id: str
    ) -> None: ...

    async def report_environment(
        self,
        *,
        owner_actor_id: str,
        name: str,
        agent_version: str | None,
        codex_version: str | None,
        roots: list[str],
        ceiling: dict,
        device_id: str | None = None,
        host: str | None = None,
        os: str | None = None,
    ) -> str:
        """本地 link 报到，置为在线，返回机器的 id。报了设备编号（0.5.2 起）就按编号认：有就更新，没有就认领
        同名、还没编号的那条，再没有就建；没报编号（老代理）按名字认（账 143）。"""
        ...

    async def assigned_environment(self, owner_actor_id: str) -> dict[str, Any] | None:
        """配给这个人的那份本地 link 所在的机器：带设备编号、最近一次看到连着的那条；没有就 None。"""
        ...

    async def set_environments_offline(
        self, owner_actor_id: str, *, except_id: str | None = None
    ) -> int:
        """把这个人名下还标着在线的机器置为离线（`except_id` 那台除外）。返回改了几台。"""
        ...

    async def list_relay_identities(self) -> list[dict[str, Any]]:
        """所有签发过会合点身份的人：`owner_actor_id` 与 `relay_user`。不含令牌。"""
        ...

    async def enroll_operator_sandbox(
        self,
        *,
        owner_actor_id: str,
        app_server_url: str,
        token_ref: str,
        codex_version: str | None,
    ) -> tuple[str, bool]: ...

    async def get_sandbox(
        self,
        sandbox_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]: ...

    async def list_sandboxes(self, *, owner_actor_id: str) -> list[dict[str, Any]]: ...

    async def current_sandbox(
        self, owner_actor_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None: ...

    async def project_for_request(
        self, *, owner_actor_id: str, request_id: str
    ) -> dict[str, Any] | None: ...

    async def register_named_project(
        self, *, owner_actor_id: str, title: str, request_id: str, digest: str
    ) -> dict[str, Any]: ...

    async def bind_project_directory(
        self,
        project_id: str,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
    ) -> None: ...

    async def create_project(
        self,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
        title: str,
        purpose: str = "user",
    ) -> str:
        """同一个人、同一台机器、同一个目录已有没归档的项目时抛 `ProjectExists`。"""
        ...

    async def get_project(
        self,
        project_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]: ...

    async def find_project(
        self,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
    ) -> dict[str, Any] | None: ...

    async def list_projects(
        self,
        *,
        owner_actor_id: str,
        include_archived: bool = False,
        page: ActivityPage | None = None,
    ) -> list[dict[str, Any]]: ...

    async def update_project(
        self,
        project_id: str,
        *,
        title: str | None = None,
        archived: bool | None = None,
    ) -> None: ...

    async def create_session(
        self,
        *,
        owner_actor_id: str,
        environment_id: str | None,
        sandbox_id: str,
        project_root: str | None,
        agent_target: str,
        kind: str,
        project_id: str | None = None,
        title: str | None = None,
        origin: str | None = None,
    ) -> str: ...

    async def attach_session_project(
        self, session_id: str, *, project_id: str
    ) -> None: ...

    async def work_change_state(
        self, session_id: str, *, lock: bool
    ) -> dict[str, Any]: ...
    async def start_session_work(
        self,
        session_id: str,
        *,
        project_id: str,
        environment_id: str,
        project_root: str,
        expected_revision: int,
    ) -> None: ...

    async def set_session_title(self, session_id: str, title: str | None) -> None: ...

    async def set_session_title_if_empty(self, session_id: str, title: str) -> None: ...

    async def active_task_of_project(
        self, project_id: str, *, lane: ProjectLane | None = None
    ) -> dict[str, Any] | None:
        """这个项目里专家还在做的那件事；没有就是 None。"""
        ...

    async def next_queued_task(
        self, project_id: str, *, lane: ProjectLane = "execution"
    ) -> dict[str, Any] | None: ...
    async def get_session(
        self,
        session_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
        visible_only: bool = False,
    ) -> dict[str, Any]: ...

    async def list_sessions(
        self,
        *,
        owner_actor_id: str,
        project_id: str | None = None,
        without_project: bool = False,
        include_archived: bool = False,
        page: ActivityPage | None = None,
    ) -> list[dict[str, Any]]: ...
    async def archive_session(self, session_id: str, *, archived: bool) -> None: ...

    async def unused_thread(
        self, session_id: str, command_id: str, thread_id: str
    ) -> bool: ...

    async def set_session_thread(self, session_id: str, thread_id: str) -> None: ...

    async def touch_session(self, session_id: str) -> None: ...

    async def cas_session_wheel(
        self,
        session_id: str,
        *,
        expected_version: int,
        wheel: str,
        active_task_id: str | None,
    ) -> int: ...

    async def append_event(
        self,
        *,
        session_id: str,
        kind: str,
        event_type: str,
        payload: dict,
        task_id: str | None = None,
        attempt_id: str | None = None,
        meter_connection_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def append_event_once(
        self,
        *,
        session_id: str,
        kind: str,
        event_type: str,
        payload: dict,
        same: dict[str, Any],
        task_id: str | None = None,
        attempt_id: str | None = None,
    ) -> dict[str, Any] | None: ...

    async def browser_event_scope(self, session_id: str, *, owner_actor_id: str) -> str:
        """Opaque invalidation stamp. The caller still has to authorize every read."""
        ...

    async def list_events(
        self,
        *,
        session_id: str,
        after_cursor: int = 0,
        limit: int = 500,
        latest_user_prompt: bool = False,
    ) -> list[dict[str, Any]]: ...

    async def latest_activity_events(
        self, *, session_id: str, after_cursor: int
    ) -> list[dict[str, Any]]: ...

    async def conversation_digests(
        self, *, project_id: str, owner_actor_id: str
    ) -> list[dict[str, Any]]: ...

    async def permission_report_payloads(
        self, *, session_id: str, report_id: str
    ) -> list[dict[str, Any]]: ...

    async def attempt_operation(
        self, owner: str, task_id: str, attempt_id: str
    ) -> dict | None: ...

    async def execution_source(
        self, session_id: str, event_id: str, owner: str
    ) -> dict | None: ...

    async def organization_meter(
        self, owner: str, reference: UUID
    ) -> dict[str, Any] | None: ...

    async def usage_origins(
        self,
        owner: str,
        *,
        reference: str | None = None,
        session_id: str | None = None,
        event: str | None = None,
    ) -> list[dict]: ...

    async def usage_history(
        self, session_id: str, thread_id: str, turn_id: str | None
    ) -> list[dict[str, Any]]: ...

    async def execution_observations(
        self,
        session_id: str,
        turn_id: str,
        thread_id: str | None,
        *,
        after_cursor: int = 0,
    ) -> list[dict]: ...

    async def list_record_events(
        self, *, session_id: str, types: tuple[str, ...], visible_only: bool = False
    ) -> list[dict[str, Any]]: ...

    async def owner_interaction_page(
        self,
        *,
        owner_actor_id: str,
        status: str | None,
        limit: int,
        after: str | None,
        expert_only: bool,
    ) -> dict[str, Any]: ...

    async def interaction_opened_cursor(
        self, *, session_id: str, interaction_id: str
    ) -> int | None: ...

    async def latest_call_event(
        self, call: dict, event_type: str, *, before: int | None = None
    ) -> dict[str, Any] | None: ...

    async def latest_task_payload(
        self, task_id: str, event_type: str
    ) -> dict[str, Any] | None: ...

    async def list_task_events(
        self, task_id: str, *, types: tuple[str, ...]
    ) -> list[dict[str, Any]]: ...

    async def list_turn_items(
        self, *, session_id: str, turn_ids: list[str]
    ) -> list[dict[str, Any]]: ...

    async def artifact_contents(self, task_id: str) -> dict[str, Any]: ...

    async def find_task_by_idempotency(
        self, *, tenant: str, owner_actor_id: str, profile_id: str, idempotency_key: str
    ) -> dict[str, Any] | None: ...

    async def unresolved_match(
        self, owner: str, project: str, question: str
    ) -> bool: ...

    async def commission_budget(self, task_id: str) -> CommissionBudget: ...

    async def increase_commission_limit(
        self, task_id: str, amount: Decimal
    ) -> None: ...

    async def insert_task(
        self,
        task: dict[str, Any],
        *,
        budget_parent: str | None = None,
        confirmed: bool = False,
    ) -> None: ...

    async def get_task(
        self,
        task_id: str,
        *,
        owner_actor_id: str | None = None,
        for_update: bool = False,
    ) -> dict[str, Any]: ...

    async def list_tasks(
        self,
        *,
        owner_actor_id: str,
        session_id: str | None = None,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def commission_tasks(
        self, *, owner_actor_id: str, project_id: str | None = None
    ) -> list[dict[str, Any]]: ...

    async def queue_environment_recovery(
        self, environment_id: str, *, owner_actor_id: str
    ) -> int:
        """为这个人的这台机器上的环境等待任务排探测命令；已有待执行探测时不重复。"""
        ...

    async def cas_task(
        self, task_id: str, *, expected_version: int, **fields: Any
    ) -> int:
        """比较交换更新 Task 的若干列；返回新 state_version。"""
        ...

    async def settle_task_budget(
        self, task_id: str, *, expected_version: int, budget: dict[str, Any]
    ) -> None: ...

    async def insert_attempt(self, attempt: dict[str, Any]) -> None: ...

    async def get_attempt(
        self, attempt_id: str, *, for_update: bool = False
    ) -> dict[str, Any]: ...

    async def update_attempt(self, attempt_id: str, **fields: Any) -> None: ...

    async def native_change_events(
        self, session_id: str, thread: str, turn: str, item: str
    ) -> list[dict[str, Any]]: ...

    async def file_version_events(
        self, session_id: str, event_id: str
    ) -> list[dict[str, Any]]: ...

    async def task_file_origins(
        self, task_id: str, *, owner_actor_id: str
    ) -> list[dict[str, str]]: ...

    async def list_attempts(self, task_id: str) -> list[dict[str, Any]]: ...

    async def insert_interaction(
        self,
        *,
        session_id: str,
        task_id: str | None,
        attempt_id: str | None,
        kind: str,
        prompt: dict,
        subject_digest: str | None,
        token: str,
        target_state_version: int | None,
        expires_at,
    ) -> str: ...

    async def get_interaction(
        self,
        interaction_id: str,
        *,
        for_update: bool = False,
        owner_actor_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_interactions(
        self, *, session_id: str, status: str | None = "pending"
    ) -> list[dict[str, Any]]: ...

    async def expire_session_wait(
        self, *, session_id: str, interaction_id: str, token: str
    ) -> bool: ...

    async def pending_resource_wait(
        self, task_id: str, request_id: str
    ) -> dict[str, Any] | None: ...
    async def retarget_resource_wait(
        self,
        task_id: str,
        interaction_id: str,
        *,
        prompt: dict[str, Any],
        target: int | None,
        previous: int | None,
    ) -> None: ...

    async def task_waits(self, task_id: str) -> list[dict[str, Any]]:
        """Outstanding decisions, including those awaiting timeout settlement. Lock the task first."""
        ...

    async def point_to_wait(
        self, task_id: str, *, version: int, interaction_id: str, waiting_reason: str
    ) -> None:
        """Update the compatibility pointer, without advancing the task or other requests."""
        ...

    async def consume_interaction(
        self, interaction_id: str, *, response: dict, responded_by: str
    ) -> bool:
        """原子消费：只有 pending 且未过期的那一行会被改；返回是否消费成功。"""
        ...

    async def cancel_pending_interactions(
        self, *, task_id: str, reason: str, attempt_id: str | None = None
    ) -> int: ...

    async def put_artifact(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        name: str,
        kind: str,
        content: Any,
        workspace_path: str | None = None,
        workspace_sha256: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_artifact(
        self, *, task_id: str, name: str, version: int | None = None
    ) -> dict[str, Any] | None: ...

    async def list_artifacts(self, task_id: str) -> list[dict[str, Any]]: ...

    async def list_artifacts_with_content(self, task_id: str) -> list[dict[str, Any]]:
        """底稿页用：每个名字取最新版本，带内容。"""
        ...

    async def collaboration_rules(self, owner_actor_id: str) -> CollaborationRules: ...

    async def get_prefs(self, owner_actor_id: str) -> dict[str, Any]: ...

    # ---- 长期记忆（0019 §四）----
    async def list_memories(
        self, owner_actor_id: str, *, enabled_only: bool = False
    ) -> list[dict[str, Any]]: ...

    async def insert_memory(
        self, *, owner_actor_id: str, kind: str, text: str, source: dict | None
    ) -> dict[str, Any]: ...

    async def update_memory(
        self,
        memory_id: str,
        *,
        owner_actor_id: str,
        text: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None: ...

    async def delete_memory(self, memory_id: str, *, owner_actor_id: str) -> bool: ...

    async def clear_memories(self, owner_actor_id: str) -> int: ...

    async def lock_preferences(self, owner: str) -> None: ...
    async def preference_receipt(
        self, owner: str, operation: UUID
    ) -> dict[str, Any]: ...

    async def record_preferences(
        self,
        owner: str,
        *,
        operation: UUID,
        expected_revision: int,
        policy: str,
        bindings: dict[str, Any],
        reviewer: dict | None,
    ) -> dict[str, Any]: ...

    async def lock_active_credential(
        self, owner_actor_id: str, credential_id: str
    ) -> bool: ...

    async def model_request_credential(
        self, owner: str, credential_id: str
    ) -> dict[str, Any] | None:
        """Hold the active connection revision until this claim is committed."""
        ...

    async def instruction_credential(
        self, owner: str, credential_id: str, sandbox_id: str
    ) -> dict[str, Any] | None: ...

    async def list_credentials(self, owner_actor_id: str) -> list[dict[str, Any]]: ...
    async def connection_page(
        self,
        owner: str,
        *,
        provider: str | None = None,
        status: State | None = None,
        cursor: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]: ...
    async def connection_impact(
        self, owner: str, key: UUID, *, lock: bool = False
    ) -> dict[str, Any]: ...
    async def connection_receipt(
        self, owner: str, operation: UUID
    ) -> dict[str, Any]: ...
    async def change_connection(
        self,
        owner: str,
        cmd: CreateConnection | EditConnection | Revision,
        *,
        key: UUID | None = None,
        cipher: Cipher | None = None,
    ) -> dict[str, Any]: ...

    def relay_identity_operation(
        self, owner_actor_id: str, *, limit_new_sandboxes: bool = False
    ) -> AbstractAsyncContextManager[None]:
        """Reject concurrent identity mutations; hold through external registration and commits."""
        ...

    async def create_agent_pairing(
        self, row: dict[str, Any], *, pending_limit: int = 500
    ) -> bool: ...

    async def get_agent_pairing(
        self, pairing_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None: ...

    async def agent_pairing_receipt(
        self, owner_actor_id: str, pairing_id: str
    ) -> dict[str, Any] | None: ...

    async def lookup_agent_pairing(
        self, code_hash: str, owner_actor_id: str
    ) -> dict[str, Any] | None: ...

    async def update_agent_pairing(
        self, pairing_id: str, *, expected_status: str, **fields: Any
    ) -> bool: ...

    async def mark_agent_pairing_delivered(
        self, pairing_id: str
    ) -> dict[str, Any] | None: ...

    async def current_online_environment(
        self, owner_actor_id: str
    ) -> dict[str, Any] | None: ...

    async def append_agent_audit_event(
        self,
        *,
        owner_actor_id: str,
        event_type: str,
        pairing_id: str,
        metadata: dict[str, Any],
    ) -> None: ...

    async def create_agent_install_credential(
        self,
        *,
        owner_actor_id: str,
        token_hash: str,
        expires_at,
        release_snapshot: dict[str, Any],
    ) -> None: ...

    async def agent_install_release(
        self, token_hash: str, *, now
    ) -> dict[str, Any] | None: ...

    async def consume_agent_install_credential(
        self, token_hash: str, *, now
    ) -> dict[str, Any] | None: ...

    async def cleanup_agent_onboarding(self, *, now) -> dict[str, int]: ...

    async def get_relay_identity(
        self, owner_actor_id: str
    ) -> dict[str, Any] | None: ...

    async def put_relay_identity(
        self,
        owner_actor_id: str,
        *,
        relay_user: str,
        agent_token_ciphertext: str,
        sandbox_token_ciphertext: str,
    ) -> None: ...

    async def mark_relay_registered(self, owner_actor_id: str) -> None: ...

    async def count_live_provisioned_sandboxes(self) -> int:
        """F-SBX-08：按需拉起、且没回收的沙箱数（全体用户）。"""
        ...

    async def has_live_provisioned_sandbox(self, owner_actor_id: str) -> bool: ...

    async def upsert_provisioned_sandbox(
        self,
        *,
        owner_actor_id: str,
        app_server_url: str,
        token_ref: str,
        codex_version: str | None,
        relay_user: str,
        status: str,
        model_credential_id: str | None = None,
    ) -> str: ...

    async def set_sandbox_status(
        self,
        sandbox_id: str,
        status: str,
        *,
        revision: str,
        previous: str | None = None,
    ) -> None: ...

    async def active_credential(
        self, owner_actor_id: str, *, credential_id: str
    ) -> dict[str, Any] | None: ...

    async def ledger_append(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        entry: str,
        amount: Decimal,
        tokens: dict | None = None,
        note: str | None = None,
        actor_id: str | None = None,
        model_turn_id: str | None = None,
        script_call_id: str | None = None,
        script_evidence: dict | None = None,
    ) -> None: ...

    async def record_call_poll(
        self, call: dict[str, Any], problem: str | None = None, delay: int = 0
    ) -> None: ...

    async def pending_metered_scripts(self) -> list[dict[str, Any]]: ...

    async def capability_pending_scripts(self) -> list[dict[str, Any]]: ...

    async def source_metadata(
        self, owner: str, source_id: str | UUID, version: int, source_digest: str
    ) -> RegisteredSource: ...

    async def funding_ready(self, reference: str) -> bool: ...

    async def funding_unknown(self, reference: str) -> None: ...

    async def script_budget_entries(self, call_id: str) -> dict: ...

    async def script_meters(self, owner: str, call_ids: list[UUID]) -> list[dict]: ...

    async def ledger_list(self, task_id: str) -> list[dict[str, Any]]: ...

    async def reserve_native_grant(
        self, interaction_id: str, owner: str, scope: dict
    ) -> None: ...

    async def matching_native_grant(self, owner: str, scope: dict) -> str | None: ...

    async def native_grants(self, task_id: str, owner: str) -> list[dict]: ...

    async def revoke_native_grants(
        self, task_id: str, owner: str, ids: list[str]
    ) -> list[str]: ...

    async def approval_receipt(
        self, interaction_id: str, owner: str
    ) -> dict[str, Any] | None:
        """Status only for a consumed owner interaction. Never return the previous form."""
        ...

    async def native_dispatch(
        self, channel_id: str, rpc_id: Any, thread: str, turn: str
    ) -> bool: ...

    async def native_reply_receipt(
        self,
        channel_id: str,
        rpc_id: Any,
        *,
        thread: str | None = None,
        resolved: bool = False,
    ) -> dict | None: ...

    async def native_operation_result(
        self,
        channel_id: str,
        session_id: str,
        thread: str,
        turn: str,
        item: str,
        method: str,
        status: str,
    ) -> None: ...

    async def log_approval(
        self,
        *,
        session_id: str,
        task_id: str | None,
        request_id: str,
        method: str,
        summary: dict,
        decision: str,
        source: str,
        interaction_id: str | None = None,
        wheel: str | None = None,
        step_id: str | None = None,
        channel_id: str | None = None,
        rpc_id: Any = None,
    ) -> None: ...

    async def list_approvals(
        self,
        *,
        session_id: str | None = None,
        task_id: str | None = None,
        step_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """审批日志，按时间。每一次决定一行，不论放行还是拒绝、策略还是用户（approval.md「看得见」）。"""
        ...

    async def require_clear_dispatch(self, session_id: str) -> None: ...

    async def block_queued_need(self, command: str, reason: str) -> None: ...

    async def reading_draft(
        self, owner: str, reference: UUID
    ) -> dict[str, Any] | None: ...

    async def save_reading_draft(
        self,
        owner: str,
        reference: UUID,
        signature: str,
        expires: datetime,
        draft: dict[str, Any],
    ) -> None: ...

    async def lock_turn_request(self, owner: str, request_id: str) -> None: ...

    async def accepted_request(self, owner: str, request_id: str) -> dict | None: ...

    async def record_turn_stop(
        self, owner: str, request_id: str, operation: str, turn_id: str | None
    ) -> None: ...

    async def bind_interrupt(
        self, owner: str, request_id: str, command: str
    ) -> None: ...

    async def withdraw_prepared_start(self, cmd: dict) -> None: ...

    async def task_interrupt_state(
        self, session_id: str, task_id: str, command: str
    ) -> str: ...

    async def change_task_control(
        self, task_id: str, *, revision: int, paused: bool
    ) -> None: ...

    async def cancel_task_commands(
        self, session_id: str, task_id: str
    ) -> list[str | None]: ...
    async def list_task_calls(
        self, owner: str, task_id: str
    ) -> list[dict[str, Any]]: ...

    async def cancel_before_dispatch(
        self, session_id: str, command: str, request_id: str
    ) -> bool: ...

    async def record_turn_request(self, record: dict) -> None: ...

    async def enqueue_command(
        self, *, session_id: str, sandbox_id: str, kind: str, payload: dict
    ) -> str: ...

    async def acquire_leases(self, *, runner_id: str, ttl_seconds: int) -> list[str]:
        """给有待办命令、或有委托要人推（排队、在跑、等审批）的沙箱拿租约：没有租约、租约已过期、或本来就是这个名字的才拿得到；返回拿到的沙箱 id。哪些是本进程新拿到的，由 runner 自己记（0034）。"""
        ...

    async def renew_leases(
        self, *, runner_id: str, ttl_seconds: int, generations: list[str] | None = None
    ) -> list[str]:
        """派发中只续原代次。返回仍在有效期内且已续期的沙箱。"""
        ...

    async def sandbox_generation(
        self, sandbox_id: str, *, runner_id: str, lock: bool = False
    ) -> str | None: ...

    async def sandbox_held(self, sandbox_id: str) -> bool:
        """这个沙箱现在有没有 runner 握着（租约没过期）。给页面一个真的「没有掉线」的信号。"""
        ...

    async def release_leases(self, *, runner_id: str) -> None:
        # 到期而不是删除：运行身份对这张表只有 SELECT/INSERT/UPDATE（数据库策略不发 DELETE）
        ...

    async def expire_pending_tool_approvals(
        self, *, sandbox_id: str, reason: str
    ) -> list[dict[str, Any]]:
        """接管一个沙箱时：上一个 runner 手里未决的工具审批作废（app-server 那边的请求已随连接消失，Codex 会重发）。"""
        ...

    async def claim_instruction_cleanup(
        self, sandbox_ids: list[str]
    ) -> list[tuple[str, str, str]]: ...

    async def unsettled_tasks(self, sandbox_ids: list[str]) -> list[dict[str, Any]]:
        """这些沙箱上要有人推的委托：受理了还没排进项目队列的、核验中的、排队的、在跑的、
        等着 Codex 那一轮里的请求（审批、反问）的。
        带 `request_id`（等的那一问）与 `drive_queued`（已有没做完的 task.drive）。"""
        ...

    async def projects_with_stalled_queue(self) -> list[str]:
        """有委托在排队、却没有委托占着的项目（前一位到了终态，放行那一刻没做成）。"""
        ...

    async def expired_turn_holds(self) -> list[dict[str, Any]]:
        """结束了、但 Codex 里那一轮一直没确认停下、已过 TURN_HOLD_SECONDS 的委托（SDD 0034 §三.1）。"""
        ...

    async def claim_commands(
        self, *, claimed_by: str, limit: int = COMMAND_BATCH
    ) -> list[dict[str, Any]]: ...

    async def require_dispatch(
        self, cmd: dict, *, begin: bool = False, scope: str | None = None
    ) -> None: ...

    async def bind_turn_engine(
        self, cmd: dict, thread_id: str, engine: EngineUse
    ) -> None: ...

    async def verify_start_receipt(self, cmd: dict, thread_id: str) -> None: ...

    async def bind_native_turn(self, cmd: dict, binding: dict) -> None: ...

    async def take_turn_lookup(self, runner_id: str) -> dict | None: ...

    async def verify_turn_lookup(
        self, ticket: dict, runner_id: str, turn_id: str
    ) -> int | None: ...

    async def finish_turn_lookup(self, ticket: dict, runner_id: str) -> None: ...

    async def defer_unsent_claim(self, cmd: dict) -> None: ...

    async def finish_command(
        self,
        command_id: str,
        *,
        claimed_by: str,
        claimed_at: datetime,
        lease_generation: str,
        error: str | None = None,
        start_withheld: bool = False,
    ) -> bool: ...

    async def requeue_stale_commands(self) -> int: ...

    async def get_session_by_thread(
        self, thread_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None: ...

    async def attempt_for_runtime_turn(
        self, *, session_id: str, thread_id: str, turn_id: str
    ) -> dict[str, Any] | None: ...

    async def is_accepted_user_turn(
        self, *, session_id: str, thread_id: str, turn_id: str
    ) -> bool: ...

    async def pending_mcp_item(
        self,
        session_id: str,
        thread: str,
        turn: str,
        server: str,
        tool: str,
        arguments: dict,
    ) -> dict[str, Any] | None: ...

    async def observed_mcp_call(
        self, *, session_id: str, thread_id: str, turn_id: str, call_id: str
    ) -> dict[str, Any] | None: ...

    async def test_run_for_task(self, task_id: str) -> dict[str, Any] | None:
        """这件委托是哪一次分身测试的（没有就是 None）。"""
        ...

    async def is_test_session(self, session_id: str) -> bool:
        """这段对话是分身测试的一条用例。"""
        ...

    # ---------- 委托钉住的数据（SDD 0043）----------
    async def signed_material_task(
        self,
        owner: str,
        reference: str,
        grant_id: str,
        material_id: str,
        version_no: int,
    ) -> str | None: ...

    async def material_session(self, owner: str, reference: str) -> str | None: ...

    async def pin_task_data(
        self, task_id: str, items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """钉进委托（knowbase 的资料，凭这件委托的运行授权读），接在已有的后面，各给一个
        数据编号（只插不改）。

        每份：source（knowbase）、slot、item_id、grant_id 与 grant_kind、内容版本、读法与
        摘要、权利依据、name、media_type、size_bytes、sha256。返回这件委托钉住的全部。
        """
        ...

    async def list_task_data(self, task_id: str) -> list[dict[str, Any]]:
        """这件委托钉住的数据，按次序；没钉过就是空的。"""
        ...

    async def runs_to_release(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """委托已结束、授权还没交还的：[{task_id, grant_ref}]（测试的由 knowlab 撤，不在里面）。"""
        ...

    async def claim_run_release(self, task_id: str, ref: str) -> int | None: ...

    async def finish_run_release(
        self, task_id: str, ref: str, generation: int, outcome: str
    ) -> bool: ...

    async def mark_grant_released(self, grant_id: str) -> None: ...

    async def update_test_run_if_active(self, run_id: str, **changes: Any) -> bool:
        """只在测试还在跑时改（已取消的不改回别的状态）；回改没改成。"""
        ...

    async def test_case_ref(self, task_id: str) -> str | None:
        """测试用例委托的授权 ref（knowlab 签测试授权用的 `<run_id>:<case_id>`）。"""
        ...

    async def record_deliveries(
        self, task_id: str, handback: str, files: list[tuple[str, str | None]]
    ) -> None: ...

    # ---------- 第四版：解析清单、等数据（SDD 0043 第三节）----------
    async def insert_task_resolution(self, row: dict[str, Any]) -> None:
        """清单 v2 的委托：记解析清单、授权 ref、确认与需求单、等数据状态。"""
        ...

    async def resolution_target(
        self, owner: str, resolution_id: str
    ) -> tuple[str, str, str] | None: ...

    async def get_task_resolution(
        self, task_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None: ...

    async def update_task_resolution(self, task_id: str, **fields: Any) -> None:
        """改 revision、status、detail、next_check_at、checks、demand_id、
        confirmation_id、deadline。"""
        ...

    async def due_task_resolutions(
        self, now: datetime, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """等数据、该查了的（带 task_state、owner_actor_id）。"""
        ...

    async def claim_demand_resolutions(
        self, demand_id: str, *, owner_subject: str, now: datetime, until: datetime
    ) -> list[dict[str, Any]]:
        """knowfeed 推来这张需求单办完了：把等它的、归这个用户的、眼下没人在查的几件领下来
        （领用期限 until），回领到的（带 task_state、owner_actor_id）。"""
        ...

    async def release_resolution_claim(self, task_id: str, until: datetime) -> None:
        """只放开自己领的那一次（期限值对得上）。"""
        ...

    async def duty(self, origin, *, lock=False) -> Mapping | None: ...
    async def create_duty(self, origin, config, next_at): ...
    async def approve_duty_output(self, origin, pin): ...
    async def pause_duty(self, origin, paused): ...
    async def confirm_duty_budget(self, origin, budget): ...
    async def advance_duty(self, origin, current_match, next_at): ...
    async def due_duties(self, now) -> Sequence[Mapping]: ...
    async def delay_duty(self, origin, period, retry_at, problem, state_revision): ...
    async def handoff_versions(self, request, previous, after) -> list[dict]: ...

    async def update_delivery(
        self,
        file_id: str,
        *,
        status: str,
        operation: str | None,
        confirmation_digest: str | None = None,
        reason: str | None = None,
        material_id: str | None = None,
        version_no: int | None = None,
        sha256: str | None = None,
    ) -> None: ...

    async def list_task_outputs(self, task_id: str) -> list[dict[str, Any]]: ...

    async def claim_task_resolution(
        self, task_id: str, *, now: datetime, until: datetime
    ) -> dict[str, Any] | None:
        """到点查的线领一件（还在等、眼下没人在查）；领不到回 None。"""
        ...

    async def subject_of_actor(self, actor_id: str) -> str | None:
        """本地 actor id → Casdoor 用户 id（knowbase、knowfeed 认的用户）。"""
        ...

    async def set_knowbase_session(
        self, session_id: str, knowbase_session_id: str, expires_at: datetime
    ) -> None:
        """这段对话在 knowbase 登记的会话（0048 第五节）。"""
        ...

    # ---------- 作为运行方跑分身测试（SDD 0027 §3.4）----------
    async def organization_owner(self, account: Account) -> str | None: ...

    async def organization_task(self, operation: UUID) -> dict[str, Any] | None: ...

    async def actor_for_subject(self, subject: str) -> str | None:
        """Casdoor 用户 id → 本地 actor id（测试在作者的账号下跑时用）；没登录过就是 None。"""
        ...

    async def interaction_token(
        self, *, session_id: str, interaction_id: str
    ) -> str | None:
        """交互的令牌只在 interaction/opened 事件里出现一次：测试代答时从那里取。"""
        ...

    async def record_instruction_rate(
        self, owner: str, policy: str, tariff: dict[str, Any]
    ) -> None: ...

    async def instruction_rates(
        self, owner: str, policies: list[str]
    ) -> list[dict[str, Any]]: ...

    async def insert_test_run(
        self, run: dict[str, Any], cases: list[dict[str, Any]]
    ) -> None: ...

    async def get_test_run(
        self, run_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None: ...

    async def list_test_runs(
        self, *, statuses: tuple[str, ...]
    ) -> list[dict[str, Any]]: ...

    async def update_test_run(self, run_id: str, **changes: Any) -> None: ...

    async def test_run_awaits_script_meter(self, run_id: str) -> bool: ...

    async def test_run_spent(self, run_id: str) -> Decimal: ...

    async def lock_formal_execution(self, run_id: str) -> None: ...
    async def formal_validation(
        self, owner: str, run_id: str, *, lock: bool = False
    ) -> dict[str, Any] | None: ...
    async def program_trial_usage(
        self, owner: str, run_id: str
    ) -> list[dict[str, Any]]:
        """Original usage and outstanding reservations for a completed author trial."""
        ...

    async def reconcile_test_run_spent(self, run_id: str) -> None:
        """Refresh recorded-case costs from task budgets, including late charges."""
        ...

    async def list_test_cases(
        self, run_id: str, *, case_id: str | None = None
    ) -> list[dict[str, Any]]:
        """按顺序。不带 outputs（大，要的用 get_test_case_outputs）。"""
        ...

    async def update_test_case(
        self, run_id: str, case_id: str, **changes: Any
    ) -> None: ...

    async def get_test_answer(
        self, run_id: str, question_id: str
    ) -> dict[str, Any] | None: ...

    async def insert_test_answer(
        self, run_id: str, question_id: str, answer: dict[str, Any], answered_by: str
    ) -> None: ...

    async def expired_test_runs(self, now: Any) -> list[dict[str, Any]]:
        """测试产出保留期满、该删的。"""
        ...

    async def purge_test_run(self, run_id: str) -> None:
        """删掉这次测试建的委托、对话与交回物；测试结果留着。"""
        ...

    async def get_test_case_outputs(
        self, run_id: str, case_id: str
    ) -> dict[str, Any] | None:
        """一条用例取好的产出（只读这一格）；没有就是 None。"""
        ...

    async def clear_test_outputs(self, finished_before: Any) -> None:
        """收尾早于这个时刻的测试：清空每条用例取好的产出（SDD 0037）；测试结果留着。"""
        ...

    # ---------- 作为运行方跑孵化的一轮（专家孵化方案第八节）----------
    async def insert_incubation(self, row: dict[str, Any]) -> None: ...

    async def get_incubation(
        self, incubation_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None: ...

    async def list_incubations(
        self, *, statuses: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        """按受理先后。"""
        ...

    async def update_incubation(self, incubation_id: str, **changes: Any) -> None: ...


class WorkbenchStores(Protocol):
    def __call__(self) -> AbstractAsyncContextManager[WorkbenchStore]:
        """开一个工作单元，给出它的账。退出时连接归还。"""
        ...
