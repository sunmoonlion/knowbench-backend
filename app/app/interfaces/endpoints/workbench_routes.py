"""工作台的网页接口（通道①）。身份从 web 浏览器会话取（OIDC），不信任客户端自报；每次读取重新授权（I3）。

路径前缀 /api/workbench。开关 WORKBENCH_ENABLED。契约版本 1；改字段按 C-C4 双端一起测。
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import UUID4, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.application.errors.exceptions import AppException
from app.application.workbench.agent_download import (
    InvalidRange,
    ReleaseIdentity,
    ReleaseUnavailable,
    byte_range,
)
from app.application.workbench.agent_service import (
    CLONE_TIMEOUT_SECONDS,
    MAX_PATH_CHARS,
    MAX_READ_BYTES,
    AgentService,
    AgentServiceFailed,
    AgentServiceUnconfigured,
    inspect_link,
    relay_target,
    validate_file_revision,
    validate_path,
)
from app.application.workbench.commission_control import (
    CancelRequest,
    ScheduleRequest,
    change_schedule,
)
from app.application.workbench.execution_evidence import (
    ExecutionEvidence,
    execution_evidence,
)
from app.application.workbench.expert_data import ensure_data_session
from app.application.workbench.file_versions import FileVersions, read_file_versions
from app.application.workbench.interactions import answer_interaction
from app.application.workbench.ledger import Ledger, task_summary
from app.application.workbench.model_preferences import (
    PreferenceChange,
    apply_preferences,
    model_settings,
)
from app.application.workbench.native_grants import native_permissions
from app.application.workbench.project_service import ProjectService
from app.application.workbench.provisioning import (
    ProvisioningUnavailable,
    SandboxProvisioning,
)
from app.application.workbench.run_files import task_dossier
from app.application.workbench.session_service import SessionService
from app.application.workbench.tokens import TokenIssuer, exp_of
from app.application.workbench.turn_models import TurnChoice
from app.application.workbench.usage_origin import UsageOrigin, usage_origin
from app.bootstrap.workbench import (
    agent_release_store,
    build_agent_service,
    build_provisioner,
    build_relay_admin,
    knowbase_v2,
    reviewer_choices,
)
from app.bootstrap.workbench import (
    web_workbench_store as workbench_store,
)
from app.domain.security import Principal
from app.domain.workbench.engine_compatibility import approved_release, command_release
from app.domain.workbench.errors import (
    MachineNotConnected,
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.message_resources import MessageResources
from app.domain.workbench.model_connections import (
    ConnectionCursor,
    CreateConnection,
    EditConnection,
    Provider,
)
from app.domain.workbench.model_connections import (
    Revision as ConnectionRevision,
)
from app.domain.workbench.model_connections import (
    State as ConnectionState,
)
from app.infrastructure.storage.postgres import get_db_session, get_postgres
from app.infrastructure.storage.redis import get_redis
from app.interfaces.endpoints.commands_wakeup import publish_commands_wakeup
from app.interfaces.http.middleware.auth import (
    get_web_current_user,
    get_web_knowbase_token_provider,
    get_web_session_check,
)
from app.interfaces.http.web.activity_pages import ActivityPages
from core.config import get_settings

# 2：项目、对话的种类（PRD/apps/investment.md）。
CONTRACT_VERSION = 2


def require_workbench_enabled() -> None:
    if not get_settings().workbench_enabled:
        raise HTTPException(status_code=404, detail="workbench is disabled")


router = APIRouter(
    prefix="/workbench",
    tags=["Workbench"],
    dependencies=[Depends(require_workbench_enabled)],
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RotateRelayIdentity(Strict):
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class RegisterEnvironment(Strict):
    name: str = Field(min_length=1, max_length=128)
    agent_version: str | None = None
    codex_version: str | None = None
    roots: list[str] = Field(default_factory=list)
    ceiling: dict[str, Any] = Field(
        default_factory=lambda: {"sandbox": "workspace-write", "network": False}
    )


class CreateSession(Strict):
    """浏览器按已核项目开会话。运行位置、沙箱和权限不由旧地址指定。"""

    kind: str = Field(pattern=r"^(chat|work|expert)$")
    project_id: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, max_length=400)


class FirstTurn(Strict):
    """The first message may decline new-conversation defaults."""

    resources: Literal["session", "none"] = "session"

    kind: Literal["chat", "work"]
    project_id: uuid.UUID | None = None
    text: str = Field(min_length=1, max_length=20000, pattern=r"\S")
    request_id: uuid.UUID
    model_choice: TurnChoice


class TurnReceipt(Strict):
    request_id: str
    session_id: uuid.UUID
    session_revision: int
    kind: str
    project_id: uuid.UUID | None
    entry: Literal["first", "followup"]
    command_id: uuid.UUID
    cursor: int
    status: Literal[
        "accepted",
        "started",
        "finished",
        "cancelled",
        "verification_required",
        "version_hold",
        "project_hold",
        "device_hold",
    ]
    turn_id: str | None


class TurnProgress(TurnReceipt):
    blocking_session: uuid.UUID | None = None


class StartTurn(Strict):
    resources: MessageResources
    model_choice: TurnChoice
    expected_revision: int | None = Field(default=None, ge=0)
    text: str = Field(min_length=1, max_length=20000)
    request_id: str = Field(min_length=1, max_length=128, pattern=r"\S")


class Interrupt(Strict):
    operation_id: uuid.UUID
    request_id: str = Field(min_length=1, max_length=128, pattern=r"\S")
    turn_id: str | None = Field(min_length=1, max_length=256, pattern=r"\S")


class Pick(Strict):
    material_id: str = Field(min_length=1, max_length=64)
    version_no: int = Field(ge=1)


class RespondInteraction(Strict):
    answer_id: uuid.UUID | None = None
    task_permission_digest: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    target_state_version: int | None = Field(default=None, strict=True, ge=0)
    token: str = Field(min_length=16)
    decision: str | None = None
    answer: dict[str, Any] | None = None
    amount: str | None = None
    subject_digest: str | None = None


def credential_cipher():
    """BYOK 凭据的对称加密（Fernet）；未配置密钥即 503。测试用依赖覆盖注入。"""
    key = get_settings().workbench_credential_key
    if not key:
        raise AppException(
            code="credential_store_unconfigured",
            status_code=503,
            msg="credential store is not configured",
        )
    from cryptography.fernet import Fernet

    return Fernet(key.encode())


def provisioning_backends():
    """供给器与会合点管理通道的客户端；未配置即 503。测试用依赖覆盖注入假的。"""
    s = get_settings()
    if not (
        s.workbench_provisioner_url
        and s.workbench_provisioner_token
        and s.workbench_relay_admin_url
        and s.workbench_relay_admin_token
    ):
        raise _http(ProvisioningUnavailable("sandbox provisioning is not configured"))
    provisioner = build_provisioner(
        url=s.workbench_provisioner_url,
        token=s.workbench_provisioner_token,
        model_provider=s.workbench_sandbox_model_provider,
        model=s.workbench_sandbox_model,
        provider_base_url=s.workbench_sandbox_provider_base_url,
    )
    admin = build_relay_admin(
        s.workbench_relay_admin_url, s.workbench_relay_admin_token
    )
    return provisioner, admin, s.workbench_relay_public_url


def sandbox_global_limit() -> int:
    """F-SBX-08 的上限；测试用依赖覆盖。"""
    return get_settings().workbench_sandbox_global_limit


def token_issuer() -> TokenIssuer | None:
    """D10：配置了签名私钥才签 JWT；否则供给走不透明随机令牌。"""
    s = get_settings()
    if not s.workbench_token_signing_key:
        return None
    return TokenIssuer(s.workbench_token_signing_key, issuer=s.workbench_token_issuer)


def agent_service() -> AgentService:
    """0022：工作台到代理的服务流。要会合点地址（与管理通道同一个根）和签名私钥；没配即 503。测试用依赖覆盖注入假的。"""
    s = get_settings()
    if not (s.workbench_relay_admin_url and s.workbench_token_signing_key):
        raise _http(AgentServiceUnconfigured("agent service channel is not configured"))
    return build_agent_service(
        s.workbench_relay_admin_url,
        TokenIssuer(s.workbench_token_signing_key, issuer=s.workbench_token_issuer),
    )


def optional_agent_service() -> AgentService | None:
    """同上，但没配就给 None：用在「问得到就核一下，问不到照做」的地方（新建项目核目录，0024）。"""
    s = get_settings()
    if not (s.workbench_relay_admin_url and s.workbench_token_signing_key):
        return None
    return build_agent_service(
        s.workbench_relay_admin_url,
        TokenIssuer(s.workbench_token_signing_key, issuer=s.workbench_token_issuer),
    )


def _actor(principal: Principal) -> str:
    if principal.actor_id is None:
        raise HTTPException(status_code=403, detail="principal has no actor id")
    return str(principal.actor_id)


# 不给浏览器的列。token_ref 是沙箱的令牌在哪（按需拉起的沙箱，它就是令牌本身）
_NEVER_TO_THE_BROWSER = frozenset({"token_hash", "token_ref", "operator_registered"})


def _plain(d: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in d.items():
        if k in _NEVER_TO_THE_BROWSER:
            continue
        out[k] = str(v) if isinstance(v, uuid.UUID) else v
    return out


def _http(exc: WorkbenchError) -> AppException:
    # 走统一的 problem+json：顶层 code / status / detail
    return AppException(code=exc.code, status_code=exc.http_status, msg=exc.message)


# ---------------- environments / sandboxes ----------------
def _machine(env):

    return {**_plain(env), "command_release": command_release(env)}


@router.get("/environments")
async def list_environments(
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    return {
        "contract_version": CONTRACT_VERSION,
        "environments": [
            _machine(e)
            for e in await repo.list_environments(owner_actor_id=_actor(principal))
        ],
    }


@router.get("/local-link")
async def local_link(
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    cipher=Depends(credential_cipher),
):
    """打开工作台时的核对（会合点备忘第五节，账 143）：配给当前账号的那份本地 link 在哪台机器上（带设备编号乙）、
    它连没连着；配置像不像是从别的电脑拷来的（第一次登记时的主机名和现在的对不上）；令牌哪天到期。
    网页拿乙和浏览器所在电脑上本地 link 自己报的编号（甲）比，不在这里判。"""
    owner = _actor(principal)
    repo = workbench_store(session)
    env = await repo.assigned_environment(owner)
    identity = await repo.get_relay_identity(owner)
    expires_at = None
    if identity and identity.get("agent_token_ciphertext"):
        try:
            token = cipher.decrypt(identity["agent_token_ciphertext"].encode()).decode()
        except Exception:  # noqa: BLE001  密文对不上就当不知道，不挡页面
            token = ""
        exp = exp_of(token) if token else None
        expires_at = datetime.fromtimestamp(exp, UTC).isoformat() if exp else None
    copied = bool(
        env
        and env.get("first_host")
        and env.get("host")
        and env["first_host"] != env["host"]
    )
    return {
        "contract_version": CONTRACT_VERSION,
        "assigned": _machine(env) if env else None,
        "copied": copied,
        "token_expires_at": expires_at,
    }


@router.post("/environments", status_code=201)
async def register_environment(
    body: RegisterEnvironment,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    async with repo.transaction():
        env_id = await repo.register_environment(
            owner_actor_id=_actor(principal),
            name=body.name,
            agent_version=body.agent_version,
            codex_version=body.codex_version,
            roots=body.roots,
            ceiling=body.ceiling,
        )
    return {"environment_id": env_id}


# ---------------- 代理（0022，账 87）：服务流给云端自用；本机访问票给网页敲回环口 ----------------
async def _ask_agent(
    service: AgentService,
    session: AsyncSession,
    principal: Principal,
    environment_id: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    wait_seconds: float | None = None,
) -> dict[str, Any]:
    repo = workbench_store(session)
    try:
        relay_user, device = await relay_target(
            repo, _actor(principal), environment_id, connected=True
        )
        params = {**(params or {}), "device_id": device}
        if wait_seconds is not None:
            return await service.call(
                relay_user, method, params, wait_seconds=wait_seconds
            )
        return await service.call(relay_user, method, params)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.delete("/environments/{environment_id}")
async def remove_environment(
    environment_id: str,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """移除一台没连着的电脑（账 179）：账 175 合并后旧配对的记录也在列表里，用户要能清掉。
    只记成 removed，不删行；连着的不许移除。"""
    repo = workbench_store(session)
    try:
        async with repo.transaction():
            await repo.remove_environment(
                environment_id, owner_actor_id=_actor(principal)
            )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return {
        "contract_version": CONTRACT_VERSION,
        "environment_id": environment_id,
        "removed": True,
    }


class LinkCheck(Strict):
    device_id: UUID4


@router.post("/environments/{environment_id}/ui-inventory")
async def link_ui_inventory(
    environment_id: uuid.UUID,
    body: LinkCheck,
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    """工具与技能中心由本人选择已配对的电脑，只查驱动和工具能力。"""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await inspect_link(
            workbench_store(session),
            service,
            _actor(principal),
            str(environment_id),
            str(body.device_id),
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/environments/{environment_id}/service")
async def agent_service_hello(
    environment_id: str,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    """经会合点服务流问代理（云端自用：成稿硬检查等）。网页看文件树不走这里，走回环口（0022 乙案）。"""
    return await _ask_agent(
        service, session, principal, environment_id, "service/hello"
    )


# ---------------- 远程登录 link 的电脑（账 165，会合点备忘第十一节）----------------
# 浏览器不在装有本地 link 的电脑上时，看文件、新建项目走这里：工作台经会合点服务流转给那台电脑上的本地 link，
# 内容只在内存里经过、不落盘、不记日志（访问令牌也一样）。能不能读、写到哪，照旧由本地 link 按白名单判。
class DirectoryTarget(Strict):
    project_id: uuid.UUID
    device_id: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=MAX_PATH_CHARS)


class RemoteFolder(DirectoryTarget):
    request_id: uuid.UUID


class RemoteCloneAuth(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str | None = Field(default=None, max_length=256)
    token: str = Field(min_length=1, max_length=4096)


class RemoteClone(RemoteFolder):
    url: str = Field(min_length=1, max_length=2048)
    auth: RemoteCloneAuth | None = None


@router.get("/environments/{environment_id}/remote/fs/dir")
async def remote_directory(
    environment_id: str,
    path: str = Query(min_length=1, max_length=MAX_PATH_CHARS),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    return await _ask_agent(
        service,
        session,
        principal,
        environment_id,
        "fs/readDirectory",
        {"path": _checked_path(path)},
    )


@router.get("/environments/{environment_id}/remote/fs/meta")
async def remote_metadata(
    environment_id: str,
    path: str = Query(min_length=1, max_length=MAX_PATH_CHARS),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    return await _ask_agent(
        service,
        session,
        principal,
        environment_id,
        "fs/getMetadata",
        {"path": _checked_path(path)},
    )


@router.get("/environments/{environment_id}/remote/fs/file")
async def remote_file(
    environment_id: str,
    path: str = Query(min_length=1, max_length=MAX_PATH_CHARS),
    offset: int = Query(default=0, ge=0),
    length: int = Query(default=MAX_READ_BYTES, ge=1, le=MAX_READ_BYTES),
    version: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    """工作台文件预览。每段都核设备与归属，续读必须带首段版本。"""
    if offset and version is None:
        raise AppException(
            code="file_version_required", status_code=422, msg="File revision required"
        )
    block = await _ask_agent(
        service,
        session,
        principal,
        environment_id,
        "fs/readFile",
        {
            "path": _checked_path(path),
            "offset": offset,
            "length": length,
            **({"version": version} if version else {}),
        },
    )
    observed = block.get("version")
    if version and observed != version:
        raise AppException(
            code="file_changed", status_code=409, msg="File revision changed"
        )
    try:
        validate_file_revision(observed)
    except AgentServiceFailed as exc:
        raise _http(exc) from exc
    return {
        k: block[k]
        for k in ("size", "mtime", "eof", "content", "version")
        if k in block
    }


class DirectoryOperation(DirectoryTarget):
    request_id: uuid.UUID | None = None
    operation: Literal["folder", "clone"]


async def _directory_operation(
    service: AgentService,
    session: AsyncSession,
    principal: Principal,
    environment_id: str,
    body: RemoteFolder | DirectoryOperation,
    *,
    action: Literal["check", "receipt", "folder", "clone"],
) -> dict[str, Any]:
    operation = body.operation if isinstance(body, DirectoryOperation) else action
    scope = {
        **({"request_id": str(body.request_id)} if body.request_id else {}),
        "project_id": str(body.project_id),
        "device_id": body.device_id,
        "path": body.path,
    }
    owner = _actor(principal)
    projects = ProjectService(workbench_store(session), service)

    async def verify() -> str:
        async with projects.repo.transaction():
            return await projects.check_preparation(
                owner,
                environment_id,
                project_id=str(body.project_id),
                device_id=body.device_id,
                path=body.path,
                operation=operation,
            )

    try:
        relay = await verify()
        expected = {**scope, "operation": operation}
        if action == "check":
            return expected
        params: dict[str, Any] = dict(expected if action == "receipt" else scope)
        if isinstance(body, RemoteClone):
            params["url"] = body.url
            if body.auth is not None:
                params["auth"] = body.auth.model_dump(exclude_none=True)
        result = await service.call(
            relay,
            "projects/" + action,
            params,
            wait_seconds=CLONE_TIMEOUT_SECONDS if action == "clone" else None,
        )
        if await verify() != relay:
            raise MachineNotConnected("the paired account changed")
        if action == "receipt" and not body.request_id:
            try:
                expected["request_id"] = str(uuid.UUID(str(result.get("request_id"))))
            except ValueError as exc:
                raise AgentServiceFailed("missing original request number") from exc
        if any(result.get(key) != value for key, value in expected.items()):
            raise AgentServiceFailed("unexpected directory receipt")
        if operation == "folder" and isinstance(result.get("created"), bool):
            return {**expected, "created": result["created"]}
        if (
            operation == "clone"
            and "branch" in result
            and isinstance(result["branch"], str | None)
        ):
            return {**expected, "branch": result["branch"]}
        raise AgentServiceFailed("incomplete directory receipt")
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/environments/{environment_id}/projects/check")
async def check_local_project_operation(
    environment_id: str,
    body: DirectoryOperation,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    """目录窗口直连本机 Link 前核对当前项目、设备和范围，不操作文件。"""
    return await _directory_operation(
        service, session, principal, environment_id, body, action="check"
    )


@router.post("/environments/{environment_id}/remote/projects/receipt")
async def remote_project_receipt(
    environment_id: str,
    body: DirectoryOperation,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    """目录窗口按原号回查，换窗口时按项目、设备、目录和动作查唯一回执。路径不进查询串。"""
    return await _directory_operation(
        service, session, principal, environment_id, body, action="receipt"
    )


@router.post("/environments/{environment_id}/remote/projects/folder")
async def remote_project_folder(
    environment_id: str,
    body: RemoteFolder,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    return await _directory_operation(
        service, session, principal, environment_id, body, action="folder"
    )


@router.post("/environments/{environment_id}/remote/projects/clone")
async def remote_project_clone(
    environment_id: str,
    body: RemoteClone,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: AgentService = Depends(agent_service),
):
    return await _directory_operation(
        service, session, principal, environment_id, body, action="clone"
    )


def _checked_path(path: str) -> str:
    try:
        return validate_path(path)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/environments/{environment_id}/local-ticket")
async def local_agent_ticket(
    environment_id: str,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    issuer: TokenIssuer | None = Depends(token_issuer),
):
    """0022 乙案：网页要一张票，拿去敲那台电脑上代理的回环口（127.0.0.1:47811）。
    文件内容不经工作台；这里只核这台电脑是不是他的、他配对过没有，然后签 10 分钟的票。"""
    if issuer is None:
        raise _http(AgentServiceUnconfigured("ticket signing is not configured"))
    repo = workbench_store(session)
    try:
        relay_user, device = await relay_target(repo, _actor(principal), environment_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc
    issued = issuer.local_agent_ticket(relay_user, device_id=device)
    return {
        "ticket": issued.token,
        "expires_at": issued.expires_at,
        "relay_user": relay_user,
        "device_id": device,
    }


@router.get("/sandboxes")
async def list_sandboxes(
    for_start: bool = Query(default=False),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    if for_start:
        # 首页及请专家入口仅需知道本次能否开始。设置页仍可查完整登记历史。
        current = await SessionService(repo).start_sandbox(_actor(principal))
        return {
            "contract_version": CONTRACT_VERSION,
            "sandboxes": [{"id": str(current["id"]), "status": current["status"]}]
            if current
            else [],
        }
    return {
        "contract_version": CONTRACT_VERSION,
        "sandboxes": [
            _plain(x)
            for x in await repo.list_sandboxes(owner_actor_id=_actor(principal))
        ],
    }


# ---------------- sessions ----------------
@router.post("/sessions", status_code=201)
async def create_session(
    body: CreateSession,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    try:
        async with repo.transaction():
            result = await SessionService(repo).start(
                owner_actor_id=_actor(principal),
                kind=body.kind,
                project_id=body.project_id,
                title=body.title,
            )
            created = await repo.get_session(result["session_id"])
            await repo.enqueue_command(
                session_id=result["session_id"],
                sandbox_id=str(created["sandbox_id"]),
                kind="session.start_thread",
                payload={},
            )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    await publish_commands_wakeup()
    return result


@router.get("/sessions")
async def list_sessions(
    project_id: str | None = Query(default=None, max_length=64),
    without_project: bool = Query(default=False),
    limit: int | None = Query(default=None, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=160),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """我的对话。可只要某个项目里的，或只要不属于任何项目的聊天。"""
    repo = workbench_store(session)
    if project_id is not None:
        try:
            await repo.get_project(project_id, owner_actor_id=_actor(principal))
        except WorkbenchError as exc:
            raise _http(exc) from exc
    pages = ActivityPages(
        _actor(principal),
        "sessions",
        limit,
        cursor,
        project_id=project_id,
        without_project=without_project,
    )
    rows = await repo.list_sessions(
        owner_actor_id=pages.actor,
        project_id=project_id,
        without_project=without_project,
        page=pages.page,
    )
    return {
        "contract_version": CONTRACT_VERSION,
        **pages.result("sessions", [_plain(x) for x in rows]),
    }


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    try:
        return await SessionService(workbench_store(session)).view(
            session_id, owner_actor_id=_actor(principal)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/turn-models")
async def preview_turn_models(
    response: Response,
    kind: Literal["chat", "work"] | None = None,
    project_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await SessionService(workbench_store(session)).preview_turn_models(
            _actor(principal),
            kind=kind,
            project_id=str(project_id) if project_id else None,
            session_id=str(session_id) if session_id else None,
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


async def _submit_turn(repo, owner, body, user_token, session_id=None):
    try:
        args = (
            {
                "first_kind": body.kind,
                "resources": MessageResources(mode=body.resources),
                "project_id": str(body.project_id) if body.project_id else None,
            }
            if session_id is None
            else {
                "expected_revision": body.expected_revision,
                "resources": body.resources,
            }
        )
        current, receipt = await SessionService(repo).accept_user_turn(
            session_id,
            owner,
            body.text,
            str(body.request_id),
            model_choice=body.model_choice,
            **args,
        )
        if receipt.pop("_replay", False):
            return receipt
        if current.get("kind") != "expert":
            await ensure_data_session(repo, knowbase_v2(), current, user_token)
    except WorkbenchError as exc:
        raise _http(exc) from exc
    await publish_commands_wakeup()
    return receipt


@router.post("/turn-requests", status_code=202, response_model=TurnReceipt)
async def first_turn(
    body: FirstTurn,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    user_token: Callable[[], Awaitable[str]] = Depends(get_web_knowbase_token_provider),
):
    """Home composer. Create the session, event and command together under the original id."""
    return await _submit_turn(
        workbench_store(session), _actor(principal), body, user_token
    )


@router.get(
    "/turn-requests/{request_id}",
    response_model=TurnProgress,
    response_model_exclude_unset=True,
)
async def lookup_turn(
    request_id: uuid.UUID,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """Recover the signed-in person's submission after a lost reply. Never start execution."""
    try:
        return await SessionService(workbench_store(session)).lookup_turn(
            _actor(principal), str(request_id)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/sessions/{session_id}/turns", status_code=202)
async def start_turn(
    session_id: str,
    body: StartTurn,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    user_token: Callable[[], Awaitable[str]] = Depends(get_web_knowbase_token_provider),
):
    return await _submit_turn(
        workbench_store(session), _actor(principal), body, user_token, session_id
    )


@router.post("/sessions/{session_id}/interrupt", status_code=202)
async def interrupt(
    session_id: str,
    body: Interrupt,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    try:
        result = await SessionService(repo).interrupt_user_turn(
            session_id,
            _actor(principal),
            body.turn_id,
            request_id=body.request_id,
            operation_id=str(body.operation_id),
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    if result.pop("_wake", False):
        await publish_commands_wakeup()
    return result


@router.get("/usage/{reference}", response_model=UsageOrigin)
async def locate_usage(
    reference: uuid.UUID,
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """本人从账户原用量查回原会话步骤或本人程序试跑。只读，不能恢复或重发。"""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await usage_origin(
            workbench_store(session), _actor(principal), str(reference)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/sessions/{session_id}/usage")
async def session_usage(
    session_id: str,
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """会话费用面板只读原模型估算与可核的账户计量凭据。"""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        usage = await SessionService(workbench_store(session)).usage(
            session_id,
            owner_actor_id=_actor(principal),
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return {"contract_version": CONTRACT_VERSION, **usage}


@router.get(
    "/sessions/{session_id}/events/{event_id}/execution",
    response_model=ExecutionEvidence,
)
async def execution_detail(
    session_id: uuid.UUID,
    event_id: uuid.UUID,
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """聊天、工作及专家尝试的执行信息。只读原事件，不重放模型或工具。"""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await execution_evidence(
            workbench_store(session), str(session_id), str(event_id), _actor(principal)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(
    "/sessions/{session_id}/events/{event_id}/file-versions",
    response_model=FileVersions,
)
async def file_versions(
    session_id: uuid.UUID,
    event_id: uuid.UUID,
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """工作和专家页展开文件差异时，按本人原变更核对回合前后的内容版本。"""
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await read_file_versions(
            workbench_store(session), str(session_id), str(event_id), _actor(principal)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/sessions/{session_id}/events")
async def list_events(
    session_id: str,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
    latest_user_prompt: bool = False,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    try:
        owner = _actor(principal)
        await repo.get_session(session_id, owner_actor_id=owner)
        stamp = await repo.browser_event_scope(session_id, owner_actor_id=owner)
        events = await repo.list_events(
            session_id=session_id,
            after_cursor=after,
            limit=limit,
            latest_user_prompt=latest_user_prompt,
        )
        if stamp != await repo.browser_event_scope(session_id, owner_actor_id=owner):
            raise StaleStateVersion("Conversation access changed")
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return {
        "contract_version": CONTRACT_VERSION,
        "access_revision": stamp,
        "linked_cursors": not latest_user_prompt,
        "events": events,
        "next_cursor": events[-1]["cursor"] if events else after,
    }


def sse_frame(ev: dict[str, Any]) -> str:
    """一帧 SSE。不带 `event:` 名：浏览器 EventSource 只把无名（或名为 message）的帧交给 onmessage，
    带了事件名（如 turn/completed）的帧会被静默丢掉。事件类型在 data 里的 `type` 字段。"""
    return f"id: {ev.get('cursor')}\ndata: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"


async def stream_session_events(
    *,
    fetch_after: Callable[[int], Awaitable[list[dict[str, Any]]]],
    wait_wakeup: Callable[[float], Awaitable[bool]],
    is_disconnected: Callable[[], Awaitable[bool]],
    session_current: Callable[[], Awaitable[bool]],
    access_current: Callable[[], Awaitable[bool]],
    after: int = 0,
    poll_seconds: float = 2.0,
    keepalive_seconds: float = 15.0,
) -> AsyncIterator[str]:
    """事件流的核心循环。数据库是唯一的顺序来源：Redis 消息只当"有新事件"的唤醒信号，醒了（或每 poll_seconds）
    就按 cursor 取 last 之后的全部事件依次发出——所以只写库、没发 Redis 的事件（任务状态、任务运行时步骤、用户发言）
    也能实时到，而且不会因为先收到后面的事件而把前面没发布的跳过（KIND 09 实测：委托状态要刷新才出现）。
    空闲 keepalive_seconds 发一行 SSE 注释保活（EventSource 忽略注释）。"""

    async def revoked() -> str | None:
        if not await session_current():
            return "event: session-expired\ndata: {}\n\n"
        try:
            if not await access_current():
                return "event: access-changed\ndata: {}\n\n"
        except WorkbenchError:
            return "event: conversation-unavailable\ndata: {}\n\n"
        return None

    last = after
    idle = 0.0
    while True:
        if ended := await revoked():
            yield ended
            return
        try:
            events = await fetch_after(last)
        except WorkbenchError:
            yield "event: conversation-unavailable\ndata: {}\n\n"
            return
        for ev in events:
            # A client can stop reading mid-batch and resume after logout.
            if ended := await revoked():
                yield ended
                return
            last = max(last, int(ev["cursor"]))
            yield sse_frame(ev)
        if events:
            idle = 0.0
        if await is_disconnected():
            return
        woke = await wait_wakeup(poll_seconds)
        if not woke:
            idle += poll_seconds
            if idle >= keepalive_seconds:
                if ended := await revoked():
                    yield ended
                    return
                idle = 0.0
                yield ": keepalive\n\n"


@router.get("/sessions/{session_id}/stream")
async def stream_events(
    session_id: str,
    request: Request,
    after: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_web_current_user),
    session_current: Callable[[], Awaitable[bool]] = Depends(get_web_session_check),
    access_revision: str | None = Query(default=None, pattern="^[0-9a-f]{64}$"),
):
    """Redis 只唤醒。按原登录和当前会话范围重新核对，断开后由浏览器重新补读。"""
    owner = _actor(principal)
    # Never hold the initial request transaction open for the lifetime of the stream.
    try:
        async with get_postgres().session_factory() as session:
            repo = workbench_store(session)
            await repo.get_session(session_id, owner_actor_id=owner)
            stamp = access_revision or await repo.browser_event_scope(
                session_id, owner_actor_id=owner
            )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    channel = f"{get_settings().workbench_redis_key_prefix}:session:{session_id}:events"

    async def gen():
        pubsub = get_redis().client.pubsub()
        await pubsub.subscribe(channel)

        async def access_current() -> bool:
            async with get_postgres().session_factory() as db:
                current = await workbench_store(db).browser_event_scope(
                    session_id, owner_actor_id=owner
                )
                return current == stamp

        async def fetch_after(cursor: int) -> list[dict[str, Any]]:
            async with get_postgres().session_factory() as s2:
                repo = workbench_store(s2)
                await repo.get_session(session_id, owner_actor_id=owner)
                return await repo.list_events(
                    session_id=session_id, after_cursor=cursor, limit=1000
                )

        async def wait_wakeup(wait_seconds: float) -> bool:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=wait_seconds
            )
            return message is not None

        try:
            async for frame in stream_session_events(
                fetch_after=fetch_after,
                wait_wakeup=wait_wakeup,
                is_disconnected=request.is_disconnected,
                session_current=session_current,
                access_current=access_current,
                after=after,
            ):
                yield frame
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


# ---------------- tasks ----------------
@router.get("/tasks")
async def list_tasks(
    session_id: str | None = None,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    return {
        "contract_version": CONTRACT_VERSION,
        "tasks": [
            {**task_summary(t), "dossier": await task_dossier(repo, t)}
            for t in await repo.list_tasks(
                owner_actor_id=_actor(principal), session_id=session_id
            )
        ],
    }


@router.get("/tasks/{task_id}")
async def get_task(
    task_id: str,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    try:
        return await Ledger(workbench_store(session)).task_view(
            task_id, owner_actor_id=_actor(principal)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


class RevokeNativePermissions(Strict):
    grant_ids: list[uuid.UUID] = Field(min_length=1)


@router.get("/tasks/{task_id}/native-permissions")
async def task_native_permissions(
    task_id: uuid.UUID,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """Execution sidebar and closed-task history for the original grantor."""
    try:
        return await native_permissions(
            workbench_store(session), str(task_id), _actor(principal)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/tasks/{task_id}/native-permissions/revoke")
async def revoke_native_permissions(
    task_id: uuid.UUID,
    body: RevokeNativePermissions,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """Revoke one permission or the exact list confirmed in the execution sidebar."""
    try:
        return await native_permissions(
            workbench_store(session),
            str(task_id),
            _actor(principal),
            revoke=sorted({str(item) for item in body.grant_ids}),
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post(
    "/tasks/{task_id}/control",
    responses={202: {"description": "Cancellation accepted"}},
)
async def control_task(
    task_id: uuid.UUID,
    body: ScheduleRequest | CancelRequest,
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    """The original commission and queue screens submit the same owner decision."""
    repo = workbench_store(session)
    try:
        if isinstance(body, CancelRequest):
            result = await Ledger(repo).request_cancel(
                str(task_id), owner_actor_id=_actor(principal), control=body
            )
            response.status_code = 202
        else:
            result = await change_schedule(repo, str(task_id), _actor(principal), body)
    except WorkbenchError as exc:
        raise _http(exc) from exc
    await publish_commands_wakeup()
    return result


# ---------------- sandbox provisioning (0003 D9) ----------------
def _provisioning(
    session: AsyncSession,
    principal: Principal,
    cipher,
    backends,
    issuer=None,
    global_limit: int = 0,
) -> SandboxProvisioning:
    provisioner, relay_admin, relay_public_url = backends
    return SandboxProvisioning(
        workbench_store(session),
        cipher=cipher,
        provisioner=provisioner,
        relay_admin=relay_admin,
        relay_public_url=relay_public_url,
        issuer=issuer,
        global_limit=global_limit,
        records_url=records_mcp_url(),
    )


def records_mcp_url() -> str:
    """沙箱里要不要配读项目记录的工具服务：开关开着、地址也配了才配。"""
    s = get_settings()
    return s.workbench_records_mcp_url if s.workbench_records_mcp_enabled else ""


@router.get("/token-keys")
async def token_keys(issuer: TokenIssuer | None = Depends(token_issuer)):
    """公钥集（JWKS）：边缘与知识服务用它就地验工作台签发的令牌（D10）。未配签名密钥时为空。"""
    if issuer is None:
        return {"keys": []}
    return issuer.public_jwks()


@router.get("/agent/download")
async def agent_download(principal: Principal = Depends(get_web_current_user)):
    descriptor = get_settings().workbench_agent_download
    if descriptor and not approved_release(
        descriptor.version, descriptor.codex_version
    ):
        descriptor = None
    return {
        "contract_version": CONTRACT_VERSION,
        "download": descriptor.public_descriptor() if descriptor else None,
    }


@router.get("/agent/package")
@router.head("/agent/package")
def agent_package(
    request: Request, principal: Principal = Depends(get_web_current_user)
):
    settings = get_settings()
    release = settings.workbench_agent_download
    if (
        not release
        or not approved_release(release.version, release.codex_version)
        or release.mode != "object-storage"
        or not release.object_key
    ):
        raise HTTPException(404, "agent_download_unavailable")
    if request.query_params:
        raise HTTPException(400, "agent_download_parameters_not_supported")
    etag = f'"{release.zip_sha256}"'
    headers = {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Cache-Control": "no-store",
        "X-Checksum-Sha256": release.zip_sha256,
        "X-Manifest-Sha256": release.manifest_sha256,
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": 'attachment; filename="windows-x64.zip"',
    }
    requested = request.headers.get("range") if request.method == "GET" else None
    if request.headers.get("if-range") not in (None, etag):
        requested = None
    try:
        span = byte_range(requested, release.size_bytes)
    except InvalidRange:
        return Response(
            status_code=416,
            headers={
                **headers,
                "Content-Range": f"bytes */{release.size_bytes}",
            },
        )
    identity = ReleaseIdentity(
        release.object_key,
        release.size_bytes,
        release.zip_sha256,
        release.manifest_sha256,
    )
    store = agent_release_store(settings)
    try:
        object_etag = store.check(identity)
        length = span[1] - span[0] + 1 if span else release.size_bytes
        headers["Content-Length"] = str(length)
        if span:
            headers["Content-Range"] = f"bytes {span[0]}-{span[1]}/{release.size_bytes}"
        if request.method == "HEAD":
            store.close()
            return Response(headers=headers, media_type="application/zip")
        transfer = store.open(identity, object_etag, span)
    except ReleaseUnavailable as exc:
        store.close()
        raise HTTPException(503, "agent_download_unavailable") from exc
    except Exception:
        store.close()
        raise
    return _PackageResponse(
        transfer.chunks(),
        transfer=transfer,
        status_code=206 if span else 200,
        headers=headers,
        media_type="application/zip",
    )


class _PackageResponse(StreamingResponse):
    """Close upstream even when the client disconnects before consuming the iterator."""

    def __init__(self, *args, transfer, **kwargs):
        super().__init__(*args, **kwargs)
        self.transfer = transfer

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self.transfer.close)


@router.post("/sandboxes/provision")
async def provision_sandbox(
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    cipher=Depends(credential_cipher),
    backends=Depends(provisioning_backends),
    issuer: TokenIssuer | None = Depends(token_issuer),
    global_limit: int = Depends(sandbox_global_limit),
):
    """用设置页登记的 key 给这个用户拉起（或更新）他的沙箱。首次同时签发会合点身份，代理令牌只在这次响应里。
    全局在跑沙箱数到上限时，新用户得到 503 sandbox_capacity_full（F-SBX-08）。"""
    try:
        result = await _provisioning(
            session, principal, cipher, backends, issuer, global_limit
        ).provision(_actor(principal))
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return {"contract_version": CONTRACT_VERSION, **result}


@router.post("/sandboxes/relay-identity/rotate")
async def rotate_relay_identity(
    body: RotateRelayIdentity,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    cipher=Depends(credential_cipher),
    backends=Depends(provisioning_backends),
    issuer: TokenIssuer | None = Depends(token_issuer),
):
    """撤换会合点令牌（D10）：旧的按 jti 吊销并推到会合点，新代理令牌只在这次响应里。沙箱在线则滚动。"""
    try:
        result = await _provisioning(
            session, principal, cipher, backends, issuer
        ).rotate_relay_identity(_actor(principal), body.expected_revision)
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return result


@router.get("/sandboxes/provisioned")
async def provisioned_sandbox_status(
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    cipher=Depends(credential_cipher),
    backends=Depends(provisioning_backends),
):
    try:
        result = await _provisioning(session, principal, cipher, backends).status(
            _actor(principal)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return {"contract_version": CONTRACT_VERSION, **result}


@router.delete("/sandboxes/provisioned")
async def deprovision_sandbox(
    expected_sandbox_id: uuid.UUID,
    expected_revision: uuid.UUID,
    purge: bool = Query(default=False),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    cipher=Depends(credential_cipher),
    backends=Depends(provisioning_backends),
):
    try:
        result = await _provisioning(session, principal, cipher, backends).deprovision(
            _actor(principal),
            sandbox_id=str(expected_sandbox_id),
            revision=str(expected_revision),
            purge=purge,
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return {"contract_version": CONTRACT_VERSION, **result}


# ---------------- settings: prefs & credentials ----------------
@router.get("/prefs")
async def get_prefs(
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    response.headers["Cache-Control"] = "private, no-store"
    return await model_settings(
        workbench_store(session), _actor(principal), reviewer_choices()
    )


@router.put("/prefs")
async def put_prefs(
    body: PreferenceChange,
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await apply_preferences(
            workbench_store(session), _actor(principal), reviewer_choices(), body
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/prefs/receipts/{operation}")
async def preference_receipt(
    operation: uuid.UUID,
    response: Response,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await workbench_store(session).preference_receipt(
            _actor(principal), operation
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


MemoryText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)
]


class MemoryIn(Strict):
    text: MemoryText
    kind: str = Field(default="fact", pattern=r"^(fact|judgement)$")
    source: dict[str, Any] | None = None


class MemoryPatch(Strict):
    text: MemoryText | None = None
    enabled: bool | None = None


# ---- 长期记忆：关于这位用户的几条事实，每段对话开头带上（0019 §四，账 85）----
@router.get("/memories")
async def list_memories(
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    rows = await workbench_store(session).list_memories(_actor(principal))
    return {"contract_version": CONTRACT_VERSION, "memories": [_plain(r) for r in rows]}


@router.post("/memories", status_code=201)
async def add_memory(
    body: MemoryIn,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    async with repo.transaction():
        made = await repo.insert_memory(
            owner_actor_id=_actor(principal),
            kind=body.kind,
            text=body.text.strip(),
            source=body.source,
        )
    return {"contract_version": CONTRACT_VERSION, "memory": _plain(made)}


@router.patch("/memories/{memory_id}")
async def change_memory(
    memory_id: str,
    body: MemoryPatch,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    async with repo.transaction():
        changed = await repo.update_memory(
            memory_id,
            owner_actor_id=_actor(principal),
            text=body.text.strip() if body.text is not None else None,
            enabled=body.enabled,
        )
    if changed is None:
        raise HTTPException(status_code=404, detail="memory not found")
    return {"contract_version": CONTRACT_VERSION, "memory": _plain(changed)}


@router.delete("/memories/{memory_id}", status_code=204)
async def remove_memory(
    memory_id: str,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    async with repo.transaction():
        gone = await repo.delete_memory(memory_id, owner_actor_id=_actor(principal))
    if not gone:
        raise HTTPException(status_code=404, detail="memory not found")
    return Response(status_code=204)


@router.delete("/memories", status_code=200)
async def clear_memories(
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    async with repo.transaction():
        n = await repo.clear_memories(_actor(principal))
    return {"contract_version": CONTRACT_VERSION, "removed": n}


# The model settings list and the workbench readiness indicator share this page.
@router.get("/credentials")
async def list_credentials(
    provider: Provider | None = None,
    status: ConnectionState | None = None,
    cursor: ConnectionCursor | None = None,
    limit: int = Query(default=15, ge=1, le=50),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    page = await workbench_store(session).connection_page(
        _actor(principal), provider=provider, status=status, cursor=cursor, limit=limit
    )
    return {"contract_version": CONTRACT_VERSION, **page}


@router.get("/credentials/receipts/{operation}")
async def connection_receipt(
    operation: uuid.UUID,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    try:
        return await workbench_store(session).connection_receipt(
            _actor(principal), operation
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/credentials/{credential_id}/impact")
async def connection_impact(
    credential_id: uuid.UUID,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    try:
        return await workbench_store(session).connection_impact(
            _actor(principal), credential_id
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


async def change_connection(session, principal, cmd, key=None, cipher=None):
    repo = workbench_store(session)
    try:
        async with repo.transaction():
            return await repo.change_connection(
                _actor(principal), cmd, key=key, cipher=cipher
            )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/credentials", status_code=201)
async def create_connection(
    body: CreateConnection,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    cipher=Depends(credential_cipher),
):
    return await change_connection(session, principal, body, cipher=cipher)


@router.put("/credentials/{credential_id}")
async def edit_connection(
    credential_id: uuid.UUID,
    body: EditConnection,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    cipher=Depends(credential_cipher),
):
    return await change_connection(session, principal, body, credential_id, cipher)


@router.post("/credentials/{credential_id}/disable")
async def disable_connection(
    credential_id: uuid.UUID,
    body: ConnectionRevision,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    return await change_connection(session, principal, body, credential_id)


# ---------------- interactions ----------------
@router.post("/interactions/{interaction_id}/respond")
async def respond_interaction(
    interaction_id: str,
    body: RespondInteraction,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
):
    repo = workbench_store(session)
    response: dict[str, Any] = {
        k: v
        for k, v in {
            "decision": body.decision,
            "task_permission_digest": body.task_permission_digest,
            "answer": body.answer,
            "amount": body.amount,
        }.items()
        if v is not None
    }
    try:
        interaction = await repo.get_interaction(
            interaction_id, owner_actor_id=_actor(principal)
        )
        from app.domain.workbench.native_approval import visible_prompt

        if interaction["kind"] == "tool_approval" and not visible_prompt(
            interaction
        ).get("options"):
            raise StaleStateVersion("This approval has no verifiable choices")
        if body.target_state_version != interaction["target_state_version"]:
            raise StaleStateVersion("Reload the original request before replying")
        capability_call = ((interaction.get("prompt") or {}).get("subject") or {}).get(
            "capability_call_id"
        )
        if body.task_permission_digest and (
            capability_call or interaction["kind"] != "tool_approval"
        ):
            raise HTTPException(
                status_code=422,
                detail="This answer cannot grant a native task permission",
            )
        if capability_call:
            from app.bootstrap.workbench import capability_service
            from app.domain.workbench.capabilities import ActionDecision
            from app.domain.workbench.capability_contract import BusinessDecision

            if (
                body.decision not in ("accept", "decline", "accept_read_scope")
                or not body.subject_digest
                or not re.fullmatch("[0-9a-f]{64}", body.subject_digest)
                or len(body.token) > 256
                or body.answer is not None
                or body.amount is not None
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Choose an offered connector approval decision with its subject digest",
                )
            resolved = await capability_service(repo).actions.decide(
                _actor(principal),
                capability_call,
                ActionDecision(
                    decision="accept"
                    if body.decision == "accept_read_scope"
                    else body.decision,
                    remember_read=body.decision == "accept_read_scope",
                    interaction_id=uuid.UUID(str(interaction["id"])),
                    answer_id=body.answer_id,
                    target_state_version=body.target_state_version,
                    token=body.token,
                    subject_digest=body.subject_digest,
                ),
            )
            decision_view = resolved.get("business_decision")
            receipt = (
                BusinessDecision.model_validate(decision_view)
                if decision_view
                else None
            )
            return {
                "interaction_id": interaction_id,
                "session_id": str(interaction["session_id"]),
                "consumed": receipt is not None and receipt.status == "consumed",
                "business_decision": receipt.model_dump(mode="json")
                if receipt
                else None,
                "status": resolved["status"],
            }
        if body.answer_id and interaction["kind"] == "tool_approval":
            response["answer_id"] = str(body.answer_id)
        # 消费交互，并排上接着驾驶 / 把答复送到 runner 的命令（与跑分身测试共用）
        result = await answer_interaction(
            repo,
            interaction_id,
            token=body.token,
            response=response,
            owner_actor_id=_actor(principal),
            subject_digest=body.subject_digest,
            target_state_version=body.target_state_version,
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    if not result.get("replayed"):
        await publish_commands_wakeup()
    return result
