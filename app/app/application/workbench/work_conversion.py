"""Review a chat in its current scope, then bind and convert it in one transaction."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.agent_service import AgentService, validate_path
from app.application.workbench.capabilities import Capabilities
from app.application.workbench.project_service import DirectoryTarget, ProjectService
from app.domain.workbench.errors import (
    ConversationChangeRefused,
    NoSandbox,
    ProjectBusy,
    ProjectDirectoryMissing,
    ProjectHeldByExpert,
    StaleStateVersion,
    WheelHeldByOther,
)
from app.domain.workbench.projects import project_dir


class WorkReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["work"]
    session_id: UUID
    project_id: UUID
    project_title: str
    environment_id: UUID
    environment_name: str
    directory: str
    sandbox_id: UUID
    expected_revision: int = Field(ge=0, strict=True)
    cursor: int = Field(ge=0, strict=True)
    selection_revision: int = Field(ge=0, strict=True)
    capabilities: list[str]
    scope_digest: str = Field(pattern="^[a-f0-9]{64}$")


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).hexdigest()


class WorkConversion:
    def __init__(
        self,
        repo: WorkbenchStore,
        agent: AgentService | None,
        capabilities: Capabilities | None = None,
    ):
        self.repo = repo
        self.projects = ProjectService(repo, agent)
        self.capabilities = capabilities

    async def _retained(
        self, owner: str, sid: str, *, lock: bool, eligible: set | None
    ) -> tuple[dict, list[str], int]:
        # Never initialize defaults on a preview or revive an old thread configuration.
        selection = (
            await self.repo.capability_selection(owner, sid, lock=True)
            if lock
            else await self.repo.capability_runtime_by_session(sid)
        )
        if not selection:
            selection = {"revision": 0, "runtime": {}, "detail": {}}
        if selection["runtime"].get("status") in ("prepared", "applied"):
            raise ProjectBusy("finish the current turn before changing conversations")
        detail = dict(selection["detail"])
        if not isinstance(detail.get("skill_snapshot"), dict):
            detail["skills"] = []
            detail["skill_snapshot"] = {}
        detail["skill_mode"] = "explicit"
        names = []
        if any(
            detail.get(k) for k in ("tools", "skills", "formal_methods", "programs")
        ):
            if self.capabilities is None:
                raise ConversationChangeRefused("review the current capabilities")
            if lock:
                for key in sorted(detail.get("bindings", {})):
                    await self.repo.capability_asset(owner, key, lock=True)
            view = await self.capabilities.choices.view(
                owner, sid, {**selection, "detail": detail}, eligible=eligible
            )
            if view["issues"] or not view["editable"] or view["method"]:
                raise ConversationChangeRefused(
                    "check the current capabilities before switching"
                )
            tools = {
                t["key"]: f"{a['connection_name']} · {a['account_label']} · {t['name']}"
                for a in view["operation_accounts"]
                for t in a["tools"]
            }
            skills = {s["id"]: s for s in view["available_skills"]}
            names.extend(tools[key] for key in view["tools"])
            names.extend(skills[key]["name"] for key in view["skills"])
            names.extend(
                f"{item['name']} v{item['pin']['version']}" for item in view["programs"]
            )
            names.extend(
                f"{m['method_id']} v{m['version']}" for m in view["formal_methods"]
            )
        return detail, names, selection["revision"]

    async def _review(
        self,
        session: dict,
        owner: str,
        pid: str,
        *,
        lock: bool,
        eligible: set | None = None,
    ) -> tuple[WorkReview, dict, DirectoryTarget]:
        sid = str(session["id"])
        if (
            session["kind"] != "chat"
            or session["archived_at"]
            or (session["project_id"] is not None and str(session["project_id"]) != pid)
        ):
            raise ConversationChangeRefused("the conversation or its project changed")
        if session["wheel"] != "user" or session.get("active_task_id"):
            raise WheelHeldByOther("the conversation is busy", session_id=sid)
        project = await self.projects.usable(pid, owner_actor_id=owner, lock=lock)
        active = await self.repo.active_task_of_project(pid, lane="execution")
        if active:
            raise ProjectHeldByExpert(
                "the project is busy", project_id=pid, active_task_id=str(active["id"])
            )
        if project["environment_id"] is None:
            raise ProjectDirectoryMissing("choose a working directory first")
        env, target = await self.projects.online_workspace(
            owner, str(project["environment_id"]), project["workspace_root"], lock=lock
        )
        directory = validate_path(
            project_dir(project["workspace_root"], project["path"])
        )
        sandbox = await self.repo.current_sandbox(owner, for_update=lock)
        if (
            not sandbox
            or sandbox["id"] != session["sandbox_id"]
            or sandbox["status"] not in ("ready", "registered")
        ):
            raise NoSandbox("the original sandbox is unavailable")
        detail, names, revision = await self._retained(
            owner, sid, lock=lock, eligible=eligible
        )
        state = await self.repo.work_change_state(sid, lock=lock)
        if state["busy"]:
            raise ProjectBusy("finish the current turn before changing conversations")
        return (
            WorkReview(
                kind="work",
                session_id=session["id"],
                project_id=project["id"],
                project_title=project["title"],
                environment_id=env["id"],
                environment_name=env["name"],
                directory=directory,
                sandbox_id=sandbox["id"],
                expected_revision=session["state_version"],
                cursor=state["cursor"],
                selection_revision=revision,
                capabilities=names,
                scope_digest=_digest(
                    [
                        session["project_id"],
                        session["title"],
                        project["directory_verified_at"],
                        target.relay_user,
                        target.device_id,
                        env["ceiling"],
                        sandbox["provision_revision"],
                        detail,
                    ]
                ),
            ),
            detail,
            target,
        )

    async def preview(self, sid: str, owner: str, pid: str) -> WorkReview:
        session = await self.repo.get_session(sid, owner_actor_id=owner)
        review, _, _ = await self._review(session, owner, pid, lock=False)
        return review

    async def _replay(self, session: dict, digest: str) -> dict:
        events = await self.repo.list_record_events(
            session_id=str(session["id"]), types=("session/kind_changed",)
        )
        if (
            session["archived_at"]
            or not events
            or events[-1]["payload"].get("review_digest") != digest
        ):
            raise ConversationChangeRefused("the conversation has already changed")
        return session

    async def confirm(self, sid: str, owner: str, review: WorkReview) -> dict:
        pid = str(review.project_id)
        digest = _digest(review.model_dump(mode="json"))
        session = await self.repo.get_session(sid, owner_actor_id=owner)
        if session["kind"] == "work":
            return await self._replay(session, digest)
        current, detail, target = await self._review(session, owner, pid, lock=False)
        if current != review:
            raise StaleStateVersion("review the new work settings")
        # Only the server-resolved path goes to Link. No network calls under row locks.
        await self.projects.require_directory(current.directory, target)
        eligible = (
            await self.capabilities.choices.eligible_formal_refs(
                owner, detail["formal_methods"]
            )
            if self.capabilities and detail.get("formal_methods")
            else set()
        )
        async with self.repo.transaction():
            session = await self.repo.get_session(
                sid, owner_actor_id=owner, for_update=True
            )
            if session["kind"] == "work":
                return await self._replay(session, digest)
            checked, retained, _ = await self._review(
                session, owner, pid, lock=True, eligible=eligible
            )
            if checked != review:
                raise StaleStateVersion("review the new work settings")
            await self.repo.capability_save_selection(
                owner, sid, review.selection_revision, retained
            )
            await self.repo.start_session_work(
                sid,
                project_id=pid,
                environment_id=str(review.environment_id),
                project_root=review.directory,
                expected_revision=review.expected_revision,
            )
            if session["project_id"] is None:
                await self.repo.append_event(
                    session_id=sid,
                    kind="session",
                    event_type="session/project_attached",
                    payload={"project_id": pid},
                )
            await self.repo.append_event(
                session_id=sid,
                kind="session",
                event_type="session/kind_changed",
                payload={"from": "chat", "to": "work", "review_digest": digest},
            )
            return await self.repo.get_session(sid, owner_actor_id=owner)
