"""Build pre-existing workbench records only in test databases."""

from typing import Any

from app.application.workbench import collaboration_runtime
from app.application.workbench.project_service import ProjectService
from app.domain.workbench.errors import NotFound, RootOutsideWhitelist
from app.domain.workbench.projects import (
    clean_relative_path,
    clean_title,
    default_project_title,
    split_under_roots,
)


async def seed_bound_project(
    repo,
    *,
    owner_actor_id: str,
    environment_id: str,
    workspace_root: str,
    path: str | None,
    title: str | None = None,
) -> dict[str, Any]:
    """旧项目已登记路径，尚无核验时间。仅供历史数据和驱动使用。"""
    relative = clean_relative_path(path)
    async with repo.transaction():
        env = await repo.get_environment(environment_id, owner_actor_id=owner_actor_id)
        if env["status"] == "removed":
            raise NotFound("environment removed")
        if workspace_root not in env["roots"]:
            raise RootOutsideWhitelist("outside fixture roots")
        pid = await repo.create_project(
            owner_actor_id=owner_actor_id,
            environment_id=environment_id,
            workspace_root=workspace_root,
            path=relative,
            title=clean_title(title) or default_project_title(relative, workspace_root),
        )
        return ProjectService(repo)._describe(await repo.get_project(pid), env)


async def _fixture_project(
    repo, *, owner_actor_id: str, environment_id: str, directory: str
) -> dict[str, Any]:
    """为旧版会话样本准备独占项目。"""
    env = await repo.get_environment(
        environment_id, owner_actor_id=owner_actor_id, for_update=True
    )
    if env.get("status") == "removed":
        raise NotFound("environment not found", environment_id=environment_id)
    roots: list[str] = list(env.get("roots") or [])
    found = split_under_roots(directory, roots)
    if found is None:
        if roots:
            raise RootOutsideWhitelist(
                "project root is outside the environment's whitelisted roots",
                project_root=directory,
            )
        found = (directory, "")  # 这台机器没有登记白名单：目录自己当工作区
    root, relative = found
    existing = await repo.find_project(
        owner_actor_id=owner_actor_id,
        environment_id=environment_id,
        workspace_root=root,
        path=relative,
    )
    if existing is not None:
        return existing
    project_id = await repo.create_project(
        owner_actor_id=owner_actor_id,
        environment_id=environment_id,
        workspace_root=root,
        path=relative,
        title=default_project_title(relative, root),
    )
    return await repo.get_project(project_id)


async def seed_bound_session(
    repo,
    *,
    owner_actor_id: str,
    environment_id: str,
    sandbox_id: str,
    project_root: str,
    kind: str = "work",
    thread_settings: dict | None = None,
) -> dict[str, Any]:
    """仅为测试创建有目录的会话，明示工作或专家类型。"""
    async with repo.transaction():
        await repo.get_sandbox(sandbox_id, owner_actor_id=owner_actor_id)
        project = await _fixture_project(
            repo,
            owner_actor_id=owner_actor_id,
            environment_id=environment_id,
            directory=project_root,
        )
        sid = await repo.create_session(
            owner_actor_id=owner_actor_id,
            environment_id=environment_id,
            sandbox_id=sandbox_id,
            project_root=project_root,
            agent_target=collaboration_runtime.runtime.select().definition_id,
            thread_settings=thread_settings
            or {"approvalPolicy": "on-request", "sandbox": "workspace-write"},
            kind=kind,
            project_id=str(project["id"]),
        )
        await repo.append_event(
            session_id=sid,
            kind="session",
            event_type="session/created",
            payload={
                "environment_id": environment_id,
                "sandbox_id": sandbox_id,
                "project_root": project_root,
                "kind": kind,
                "project_id": str(project["id"]),
            },
        )
        return {"session_id": sid, "project_id": str(project["id"])}
