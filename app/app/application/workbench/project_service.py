"""项目先按本人和名称登记，目录须单独核对后绑定。"""

from __future__ import annotations

import hashlib
from typing import Any, NamedTuple

from app.application.ports.workbench import ActivityPage, WorkbenchStore
from app.application.workbench import commission_view
from app.application.workbench.agent_service import (
    AgentOffline,
    AgentRefused,
    AgentService,
    validate_path,
)
from app.domain.workbench.errors import (
    MachineNotConnected,
    NotFound,
    ProjectArchived,
    ProjectBusy,
    ProjectDirectoryMissing,
    ProjectExists,
    RootOutsideWhitelist,
    WorkbenchError,
)
from app.domain.workbench.projects import (
    clean_relative_path,
    clean_title,
    link_online,
    project_dir,
    split_under_roots,
    workspace_allowed,
)


def plain(row: dict[str, Any]) -> dict[str, Any]:
    """账里取出来的一行，变成能直接给接口的样子。"""
    out: dict[str, Any] = {}
    for key, value in row.items():
        if hasattr(value, "hex") and not isinstance(value, (bytes, str)):
            out[key] = str(value)
        else:
            out[key] = value
    return out


class DirectoryTarget(NamedTuple):
    relay_user: str
    device_id: str


class ProjectService:
    def __init__(self, repo: WorkbenchStore, agent: AgentService | None = None):
        self.repo = repo
        self.agent = agent

    async def require_directory(self, directory: str, target: DirectoryTarget) -> None:
        """The relay routes by account. Only the selected Link can verify its path."""
        if self.agent is None:
            raise MachineNotConnected("reconnect the selected computer")
        try:
            result = await self.agent.call(
                target.relay_user,
                "fs/getMetadata",
                {"path": directory, "device_id": target.device_id},
            )
        except AgentOffline as exc:
            raise MachineNotConnected("reconnect the selected computer") from exc
        except AgentRefused as exc:
            if exc.code == "machine_not_connected":
                raise MachineNotConnected("the connected computer changed") from exc
            raise ProjectDirectoryMissing("could not confirm this directory") from exc
        if result.get("type") != "dir":
            raise ProjectDirectoryMissing(
                "check the directory on the selected computer"
            )

    async def workspaces(self, *, owner_actor_id: str) -> list[dict[str, Any]]:
        """我的工作区：每台机器的每个根目录。增减在用户机器上的本地代理里做，这里只读。"""
        found = []
        for env in await self.repo.list_environments(owner_actor_id=owner_actor_id):
            for root in env.get("roots") or []:
                found.append(
                    {
                        "environment_id": str(env["id"]),
                        "environment_name": env["name"],
                        "online": link_online(env),
                        "root": root,
                    }
                )
        return found

    def _describe(
        self, project: dict[str, Any], env: dict[str, Any] | None
    ) -> dict[str, Any]:
        row = plain(project)
        row.pop("creation_digest", None)
        row.pop("creation_request_id", None)
        row["archived"] = project.get("archived_at") is not None
        if project["environment_id"] is None:
            row.update(
                directory=None,
                directory_status="unbound",
                environment_name=None,
                online=False,
            )
            return row
        row["directory"] = project_dir(project["workspace_root"], project["path"])
        row["directory_status"] = (
            "verified" if project.get("directory_verified_at") else "unverified"
        )
        # 机器被移除（账 179）后项目还挂着它：字段不能缺，缺了前端整份清单校验不过
        row["environment_name"] = env["name"] if env is not None else "已移除的机器"
        row["online"] = (
            env is not None
            and link_online(env)
            and workspace_allowed(env, project["workspace_root"])
        )
        return row

    async def create_named(
        self, *, owner_actor_id: str, title: str, request_id: str
    ) -> dict[str, Any]:
        name = clean_title(title)
        if not name:
            raise ValueError("project title is required")
        digest = hashlib.sha256(name.encode()).hexdigest()
        async with self.repo.transaction():
            project = await self.repo.register_named_project(
                owner_actor_id=owner_actor_id,
                title=name,
                request_id=request_id,
                digest=digest,
            )
            return self._describe(project, await self._environment(project))

    async def _environment(self, project: dict[str, Any]) -> dict[str, Any] | None:
        if project["environment_id"] is None:
            return None
        return await self.repo.get_environment(
            str(project["environment_id"]),
            owner_actor_id=str(project["owner_actor_id"]),
        )

    async def online_workspace(
        self,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        *,
        lock: bool,
    ) -> tuple[dict[str, Any], DirectoryTarget]:
        env = await self.repo.get_environment(
            environment_id, owner_actor_id=owner_actor_id, for_update=lock
        )
        if env["status"] == "removed":
            raise NotFound("environment unavailable")
        if not workspace_allowed(env, workspace_root):
            raise RootOutsideWhitelist("choose a directory under an authorized root")
        assigned = await self.repo.assigned_environment(owner_actor_id)
        identity = await self.repo.get_relay_identity(owner_actor_id)
        if (
            not link_online(env)
            or not assigned
            or str(assigned["id"]) != environment_id
            or not identity
            or not identity.get("relay_user")
            or self.agent is None
        ):
            raise MachineNotConnected("reconnect the selected computer")
        return env, DirectoryTarget(str(identity["relay_user"]), str(env["device_id"]))

    async def check_preparation(
        self,
        owner: str,
        environment_id: str,
        *,
        project_id: str,
        device_id: str,
        path: str,
        operation: str,
    ) -> str:
        """核对文件操作所指的现有项目及设备。绑定仍须另查目录实际状态。"""
        project = await self.repo.get_project(project_id, owner_actor_id=owner)
        if project["archived_at"]:
            raise ProjectArchived("restore the project before preparing its directory")
        env = await self.repo.get_environment(environment_id, owner_actor_id=owner)
        match = split_under_roots(validate_path(path), list(env.get("roots") or []))
        if not match:
            raise RootOutsideWhitelist("choose a path under a current workspace")
        root, relative = match
        relative = clean_relative_path(relative)
        if path != project_dir(root, relative) or (
            operation == "clone" and not relative
        ):
            raise RootOutsideWhitelist("choose a concrete project directory")
        env, target = await self.online_workspace(
            owner, environment_id, root, lock=False
        )
        if target.device_id != device_id:
            raise MachineNotConnected("the assigned device changed")
        if (env.get("ceiling") or {}).get("sandbox") == "read-only":
            raise AgentRefused(-32020, "local_read_only")
        if project["environment_id"] is not None and (
            str(project["environment_id"]) != environment_id
            or project_dir(project["workspace_root"], project["path"]) != path
        ):
            raise ProjectExists("project is already bound to a different directory")
        existing = await self.repo.find_project(
            owner_actor_id=owner,
            environment_id=environment_id,
            workspace_root=root,
            path=relative,
        )
        if existing and existing["id"] != project["id"]:
            raise ProjectExists("another project uses this directory")
        return target.relay_user

    async def bind_directory(
        self,
        project_id: str,
        *,
        owner_actor_id: str,
        environment_id: str,
        workspace_root: str,
        path: str,
    ) -> dict[str, Any]:
        relative = clean_relative_path(path)

        async def check(
            *, lock: bool
        ) -> tuple[dict[str, Any], dict[str, Any], DirectoryTarget]:
            project = await self.repo.get_project(
                project_id, owner_actor_id=owner_actor_id, for_update=lock
            )
            if project.get("archived_at") is not None:
                raise ProjectArchived("restore the project before choosing a directory")
            if project["environment_id"] is not None and (
                str(project["environment_id"]),
                project["workspace_root"],
                project["path"],
            ) != (environment_id, workspace_root, relative):
                raise ProjectExists("this project already has another directory")
            env, target = await self.online_workspace(
                owner_actor_id, environment_id, workspace_root, lock=lock
            )
            existing = await self.repo.find_project(
                owner_actor_id=owner_actor_id,
                environment_id=environment_id,
                workspace_root=workspace_root,
                path=relative,
            )
            if existing and existing["id"] != project["id"]:
                raise ProjectExists("another project uses this directory")
            return project, env, target

        # Only read metadata. The directory may have been prepared on a previous visit.
        _, _, target = await check(lock=False)
        directory = validate_path(project_dir(workspace_root, relative))
        await self.require_directory(directory, target)
        async with self.repo.transaction():
            current, env, confirmed = await check(lock=True)
            if confirmed != target:
                raise MachineNotConnected("the connected computer changed")
            if current.get("directory_verified_at") is None:
                await self.repo.bind_project_directory(
                    project_id,
                    owner_actor_id=owner_actor_id,
                    environment_id=environment_id,
                    workspace_root=workspace_root,
                    path=relative,
                )
                current = await self.repo.get_project(
                    project_id, owner_actor_id=owner_actor_id
                )
            return self._describe(current, env)

    async def listing(
        self,
        *,
        owner_actor_id: str,
        include_archived: bool = False,
        page: ActivityPage | None = None,
    ) -> list[dict[str, Any]]:
        projects = await self.repo.list_projects(
            owner_actor_id=owner_actor_id, include_archived=include_archived, page=page
        )
        envs = {
            str(env["id"]): env
            for env in await self.repo.list_environments(owner_actor_id=owner_actor_id)
        }
        # 清单不含已移除的机器（账 179）：项目还引用它，补查回来，名字照显示、状态算离线
        for env_id in {
            str(p["environment_id"])
            for p in projects
            if p["environment_id"] is not None
        } - set(envs):
            try:
                envs[env_id] = await self.repo.get_environment(
                    env_id, owner_actor_id=owner_actor_id
                )
            except WorkbenchError:
                pass
        return [
            self._describe(project, envs.get(str(project["environment_id"])))
            for project in projects
        ]

    async def view(
        self,
        project_id: str,
        *,
        owner_actor_id: str,
        title: str = "",
        kind: str | None = None,
    ) -> dict[str, Any]:
        """一个项目，连同它的对话与委托的摘要。"""
        project = await self.repo.get_project(project_id, owner_actor_id=owner_actor_id)
        env = await self._environment(project)
        active = await self.repo.active_task_of_project(
            str(project["id"]), lane="execution"
        )
        sessions = await self.repo.list_sessions(
            owner_actor_id=owner_actor_id, project_id=str(project["id"])
        )
        scope = await commission_view.visible(
            self.repo, owner_actor_id, str(project["id"])
        )
        linked = {str(t["id"]): item.id for item in scope for t in item.tasks}
        active_id = (
            str(active["id"]) if active and str(active["id"]) in linked else None
        )
        if title or kind:
            needle = title.strip().casefold()
            sessions = [
                s
                for s in sessions
                if (not kind or s["kind"] == kind)
                and needle in (s["title"] or "").casefold()
            ]
        return {
            "actor_id": owner_actor_id,
            "filters": {"title": title, "kind": kind},
            "project": self._describe(project, env),
            "active_task_id": active_id,
            "active_commission_id": linked.get(active_id) if active_id else None,
            "conversations": [
                {
                    "id": str(s["id"]),
                    "kind": s["kind"],
                    "title": s["title"],
                    "wheel": s["wheel"],
                    "active_task_id": (
                        str(s["active_task_id"])
                        if str(s["active_task_id"]) in linked
                        else None
                    ),
                    "last_active_at": s["last_active_at"],
                }
                for s in sessions
            ],
            "commissions": [commission_view.summary(c) for c in scope],
        }

    async def rename(
        self, project_id: str, *, owner_actor_id: str, title: str
    ) -> dict[str, Any]:
        return await self.patch(project_id, owner_actor_id=owner_actor_id, title=title)

    async def archive(
        self, project_id: str, *, owner_actor_id: str, archived: bool
    ) -> dict[str, Any]:
        return await self.patch(
            project_id, owner_actor_id=owner_actor_id, archived=archived
        )

    async def patch(
        self,
        project_id: str,
        *,
        owner_actor_id: str,
        title: str | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any]:
        cleaned = clean_title(title) if title is not None else None
        if title is not None and cleaned is None:
            raise ValueError("title must not be empty")
        async with self.repo.transaction():
            project = await self.repo.get_project(
                project_id, owner_actor_id=owner_actor_id, for_update=True
            )
            if (
                archived is False
                and project["archived_at"] is not None
                and project["environment_id"] is not None
            ):
                env_id = str(project["environment_id"])
                await self.repo.get_environment(
                    env_id, owner_actor_id=owner_actor_id, for_update=True
                )
                if await self.repo.find_project(
                    owner_actor_id=owner_actor_id,
                    environment_id=env_id,
                    workspace_root=project["workspace_root"],
                    path=project["path"],
                ):
                    raise ProjectExists("another project already uses this directory")
            if archived and await self.repo.active_task_of_project(project_id):
                raise ProjectBusy(
                    "the expert is still working in this project; it cannot be archived now"
                )
            await self.repo.update_project(project_id, title=cleaned, archived=archived)
        return (await self.view(project_id, owner_actor_id=owner_actor_id))["project"]

    async def usable(
        self, project_id: str, *, owner_actor_id: str, lock: bool = False
    ) -> dict[str, Any]:
        """要在里面开对话、请专家的项目：必须是自己的、没有归档的。"""
        project = await self.repo.get_project(
            project_id, owner_actor_id=owner_actor_id, for_update=lock
        )
        if project.get("archived_at") is not None:
            raise ProjectArchived("this project is archived; restore it first")
        return project
