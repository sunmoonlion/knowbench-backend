"""工作区、项目、对话的归属与种类（PRD/apps/investment.md 7.3）。登录的用户；只碰得到自己的。"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.workbench import commission_view
from app.application.workbench.agent_service import AgentService
from app.application.workbench.project_service import ProjectService, plain
from app.application.workbench.session_service import SessionService
from app.application.workbench.work_conversion import WorkConversion, WorkReview
from app.bootstrap.workbench import (
    capability_service,
)
from app.bootstrap.workbench import (
    web_workbench_store as workbench_store,
)
from app.domain.security import Principal
from app.domain.workbench.errors import WorkbenchError
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.endpoints.workbench_routes import (
    CONTRACT_VERSION,
    _actor,
    _http,
    optional_agent_service,
    require_workbench_enabled,
)
from app.interfaces.http.middleware.auth import get_web_current_user
from app.interfaces.http.web.activity_pages import ActivityPages

router = APIRouter(
    prefix="/workbench",
    tags=["Workbench"],
    dependencies=[Depends(require_workbench_enabled)],
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateProject(Strict):
    request_id: UUID
    title: str = Field(min_length=1, max_length=200, pattern=r"\S")


class BindDirectory(Strict):
    environment_id: UUID
    workspace_root: str = Field(min_length=1, max_length=1024)
    path: str = Field(default="", max_length=1024)


class ChangeProject(Strict):
    title: str | None = Field(default=None, min_length=1, max_length=400)
    archived: bool | None = None


class AttachProject(Strict):
    project_id: str = Field(max_length=64)


class ChangeConversation(Strict):
    title: str | None = Field(default=None, max_length=400)


@router.get("/workspaces")
async def workspaces(
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """我的工作区：每台机器的每个根目录。增减在用户机器上的本地代理里做。"""
    service = ProjectService(workbench_store(session))
    return {
        "contract_version": CONTRACT_VERSION,
        "workspaces": await service.workspaces(owner_actor_id=_actor(principal)),
    }


@router.get("/projects")
async def list_projects(
    include_archived: bool = Query(default=False),
    limit: int | None = Query(default=None, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=160),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    service = ProjectService(workbench_store(session))
    pages = ActivityPages(
        _actor(principal), "projects", limit, cursor, include_archived=include_archived
    )
    projects = await service.listing(
        owner_actor_id=pages.actor, include_archived=include_archived, page=pages.page
    )
    return {"contract_version": CONTRACT_VERSION, **pages.result("projects", projects)}


@router.post("/projects", status_code=201)
async def create_project(
    body: CreateProject,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """The project selector creates only the owner's project. No file operation."""
    try:
        return await ProjectService(workbench_store(session)).create_named(
            owner_actor_id=_actor(principal),
            title=body.title,
            request_id=str(body.request_id),
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/projects/requests/{request_id}")
async def locate_project_request(
    request_id: UUID,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """新建窗口遇到丢回包或重开时，仅查本人的原操作，不另建项目。"""
    row = await workbench_store(session).project_for_request(
        owner_actor_id=_actor(principal), request_id=str(request_id)
    )
    if not row:
        raise HTTPException(status_code=404, detail="project request unavailable")
    return {
        "id": str(row["id"]),
        "title": row["title"],
        "archived": row["archived_at"] is not None,
    }


@router.put("/projects/{project_id}/directory")
async def bind_project_directory(
    project_id: str,
    body: BindDirectory,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    agent: AgentService | None = Depends(optional_agent_service),
) -> dict[str, Any]:
    """Called by the project page after the owner chooses a prepared directory."""
    try:
        return await ProjectService(workbench_store(session), agent).bind_directory(
            project_id,
            owner_actor_id=_actor(principal),
            environment_id=str(body.environment_id),
            workspace_root=body.workspace_root,
            path=body.path,
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/projects/{project_id}")
async def get_project(
    project_id: str,
    title: str = Query(default="", max_length=200),
    kind: Literal["chat", "work", "expert"] | None = Query(default=None),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    try:
        view = await ProjectService(workbench_store(session)).view(
            project_id, owner_actor_id=_actor(principal), title=title, kind=kind
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return {"contract_version": CONTRACT_VERSION, **view}


@router.get("/tasks/{task_id}/location")
async def task_location(
    task_id: UUID,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """工作台首页从旧 ref 重开本人原委托，只返回导航所需的编号。"""
    try:
        return await commission_view.task_location(
            workbench_store(session), _actor(principal), str(task_id)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/projects/{project_id}/sessions/{session_id}/commissions")
async def session_commissions(
    project_id: UUID,
    session_id: UUID,
    selected: UUID | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=160),
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """专家会话标题下拉和直接地址共用同一份查看范围。"""
    owner = _actor(principal)
    project, conversation = str(project_id), str(session_id)
    pages = ActivityPages(
        owner, "commissions", limit, cursor, project_id=project, session_id=conversation
    )
    try:
        rows, current = await commission_view.for_session(
            workbench_store(session),
            owner,
            project,
            conversation,
            str(selected) if selected else None,
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    if pages.page and pages.page.before:
        rows = [
            row
            for row in rows
            if (row["last_active_at"], row["id"]) < pages.page.before
        ]
    return {
        "contract_version": CONTRACT_VERSION,
        "selected": current,
        **pages.result("commissions", rows),
    }


@router.patch("/projects/{project_id}")
async def change_project(
    project_id: str,
    body: ChangeProject,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """改名、归档、恢复。"""
    if body.title is None and body.archived is None:
        raise HTTPException(status_code=422, detail="nothing to change")
    service, actor = ProjectService(workbench_store(session)), _actor(principal)
    try:
        project = await service.patch(
            project_id, owner_actor_id=actor, title=body.title, archived=body.archived
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return project


@router.delete("/projects/{project_id}", status_code=204)
async def remove_project(
    project_id: str,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """侧边栏的「删除」：从工作台移除（= 归档）。用户电脑上的文件夹不动（所有者 2026-10-12 定）。"""
    try:
        await ProjectService(workbench_store(session)).archive(
            project_id, owner_actor_id=_actor(principal), archived=True
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return Response(status_code=204)


@router.delete("/sessions/{session_id}", status_code=204)
async def remove_conversation(
    session_id: str,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """侧边栏的「删除」：从工作台移除这段对话；历史与审批日志留着，不再列出。"""
    try:
        await SessionService(workbench_store(session)).archive(
            session_id, owner_actor_id=_actor(principal), archived=True
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return Response(status_code=204)


@router.post("/sessions/{session_id}/project")
async def attach_project(
    session_id: str,
    body: AttachProject,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """把不属于项目的聊天放进一个项目。放进去之后不能换。"""
    try:
        changed = await SessionService(workbench_store(session)).attach_project(
            session_id, owner_actor_id=_actor(principal), project_id=body.project_id
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return plain(changed)


@router.get("/sessions/{session_id}/work-preview")
async def work_preview(
    session_id: UUID,
    project_id: UUID,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    agent: AgentService | None = Depends(optional_agent_service),
) -> WorkReview:
    """The chat confirmation dialog reviews a target project without attaching it."""
    repo = workbench_store(session)
    try:
        return await WorkConversion(repo, agent, capability_service(repo)).preview(
            str(session_id), _actor(principal), str(project_id)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/sessions/{session_id}/kind")
async def change_kind(
    session_id: UUID,
    body: WorkReview,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
    agent: AgentService | None = Depends(optional_agent_service),
) -> dict[str, Any]:
    """The chat dialog confirms only the settings the owner reviewed."""
    repo = workbench_store(session)
    try:
        changed = await WorkConversion(repo, agent, capability_service(repo)).confirm(
            str(session_id), _actor(principal), body
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return plain(changed)


@router.patch("/sessions/{session_id}")
async def change_conversation(
    session_id: str,
    body: ChangeConversation,
    principal: Principal = Depends(get_web_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    try:
        changed = await SessionService(workbench_store(session)).rename(
            session_id, owner_actor_id=_actor(principal), title=body.title
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return plain(changed)
