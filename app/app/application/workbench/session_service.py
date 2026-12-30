"""会话与方向盘：建 Session、谁能发 turn、记事件。与 app-server 的往来由 runner 里的客户端做，这里只管账。"""

from __future__ import annotations

from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench import collaboration_runtime
from app.application.workbench.project_service import ProjectService
from app.application.workbench.turn_models import TurnChoice, TurnPreview, turn_models
from app.domain.workbench.ai_roles import INTERACTOR
from app.domain.workbench.billing_receipt import verified_receipt
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import (
    ConversationChangeRefused,
    EnvironmentOffline,
    IdempotencyConflict,
    NoSandbox,
    NotFound,
    ProjectBusy,
    ProjectDirectoryMissing,
    ProjectHeldByExpert,
    ProjectRequired,
    RootOutsideWhitelist,
    StaleStateVersion,
    WheelHeldByOther,
)
from app.domain.workbench.message_resources import MessageResources
from app.domain.workbench.pricing import conversation_usage
from app.domain.workbench.projects import (
    HANDS_ON,
    ConversationKind,
    clean_title,
    command_link_ready,
    default_title,
    matches_project_directory,
    project_dir,
    workspace_allowed,
)
from app.domain.workbench.states import Wheel
from app.domain.workbench.turn_budget import TurnScene


class SessionService:
    def __init__(self, repo: WorkbenchStore):
        self.repo = repo

    async def _start_project(
        self,
        owner: str,
        kind: ConversationKind,
        project_id: str | None,
        *,
        session: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve only the requested place. Project chat never inherits its filesystem."""
        project = None
        if project_id is not None:
            project = await ProjectService(self.repo).usable(
                project_id, owner_actor_id=owner, lock=True
            )
        if kind not in HANDS_ON:
            return project
        if not project:
            raise ProjectRequired("work and expert need a project")
        if project["environment_id"] is None or not project["workspace_root"]:
            raise ProjectDirectoryMissing("choose a working directory first")
        env_id = str(project["environment_id"])
        if session is not None and not matches_project_directory(session, project):
            raise ConversationChangeRefused("verify the original working directory")
        environment = await self.repo.get_environment(
            env_id, owner_actor_id=owner, for_update=True
        )
        if not command_link_ready(environment):
            raise EnvironmentOffline(
                "reconnect the selected computer", environment_id=env_id
            )
        if not workspace_allowed(environment, project["workspace_root"]):
            raise RootOutsideWhitelist("verify the original workspace")
        return project

    async def start_sandbox(
        self, owner: str, *, lock: bool = False
    ) -> dict[str, Any] | None:
        sandbox = await self.repo.current_sandbox(owner, for_update=lock)
        return (
            sandbox
            if sandbox and sandbox["status"] in ("registered", "ready")
            else None
        )

    async def start(
        self,
        *,
        owner_actor_id: str,
        kind: str,
        project_id: str | None = None,
        title: str | None = None,
        origin: str | None = None,
        agent_target: str | None = None,
    ) -> dict[str, Any]:
        """开一段对话。聊天可以不属于项目；工作必须属于（F-PROJ-02）。沙箱由后端取。
        origin：怎么来的（direct_answer：找专家没找到、用户让自己的模型直接答）。"""
        chosen = ConversationKind(kind)
        async with self.repo.transaction():
            project = await self._start_project(owner_actor_id, chosen, project_id)
            bound = project if chosen in HANDS_ON else None
            sandbox = await self.start_sandbox(owner_actor_id, lock=True)
            if sandbox is None:
                raise NoSandbox("no available sandbox")
            sid = await self.repo.create_session(
                owner_actor_id=owner_actor_id,
                environment_id=str(bound["environment_id"]) if bound else None,
                sandbox_id=str(sandbox["id"]),
                project_root=(
                    project_dir(bound["workspace_root"], bound["path"])
                    if bound
                    else None
                ),
                agent_target=collaboration_runtime.runtime.select(
                    target=agent_target
                ).definition_id,
                kind=chosen.value,
                project_id=str(project["id"]) if project else None,
                title=clean_title(title),
                origin=origin,
            )
            await self.repo.append_event(
                session_id=sid,
                kind="session",
                event_type="session/created",
                payload={
                    "kind": chosen.value,
                    "project_id": str(project["id"]) if project else None,
                    "sandbox_id": str(sandbox["id"]),
                },
            )
            return {
                "session_id": sid,
                "kind": chosen.value,
                "project_id": str(project["id"]) if project else None,
            }

    async def attach_project(
        self, session_id: str, *, owner_actor_id: str, project_id: str
    ) -> dict[str, Any]:
        """把不属于项目的聊天放进一个项目。放进去之后不能换、不能拿出来。"""
        async with self.repo.transaction():
            session = await self.repo.get_session(
                session_id, owner_actor_id=owner_actor_id, for_update=True
            )
            if session["kind"] != "chat" or session["archived_at"]:
                raise ConversationChangeRefused("only a current chat can be attached")
            project = await ProjectService(self.repo).usable(
                project_id, owner_actor_id=owner_actor_id, lock=True
            )
            if session["project_id"] is not None:
                if str(session["project_id"]) == project_id:
                    return session
                raise ConversationChangeRefused(
                    "this conversation already belongs to a project"
                )
            await self.repo.attach_session_project(
                session_id, project_id=str(project["id"])
            )
            await self.repo.append_event(
                session_id=session_id,
                kind="session",
                event_type="session/project_attached",
                payload={"project_id": str(project["id"])},
            )
            return await self.repo.get_session(session_id)

    async def rename(
        self, session_id: str, *, owner_actor_id: str, title: str | None
    ) -> dict[str, Any]:
        async with self.repo.transaction():
            await self.repo.get_session(
                session_id, owner_actor_id=owner_actor_id, for_update=True
            )
            await self.repo.set_session_title(session_id, clean_title(title))
            return await self.repo.get_session(session_id)

    async def archive(
        self, session_id: str, *, owner_actor_id: str, archived: bool = True
    ) -> dict[str, Any]:
        """侧边栏的「删除」：从工作台移除这段对话。专家正在这段对话里干活就不许。"""
        async with self.repo.transaction():
            session = await self.repo.get_session(
                session_id, owner_actor_id=owner_actor_id, for_update=True
            )
            if archived and session.get("active_task_id") is not None:
                raise ProjectBusy(
                    "the task runtime is still working in this conversation"
                )
            if archived and session["project_id"] is not None:
                active = await self.repo.active_task_of_project(
                    str(session["project_id"])
                )
                if active is not None and str(active["session_id"]) == str(
                    session["id"]
                ):
                    raise ProjectBusy(
                        "the expert is still working in this conversation; "
                        "it cannot be removed now"
                    )
            await self.repo.archive_session(session_id, archived=archived)
            return await self.repo.get_session(session_id)

    async def _refuse_while_expert_works(self, session: dict[str, Any]) -> None:
        """专家在这个项目里干活期间，别的对话可以聊天，不可以工作（所有者 2026-09-29 定）。"""
        if session["project_id"] is None:
            return
        if session["kind"] not in HANDS_ON:
            return
        active = await self.repo.active_task_of_project(
            str(session["project_id"]), lane="execution"
        )
        if active is not None and str(active["session_id"]) != str(session["id"]):
            raise ProjectHeldByExpert(
                "the expert is working in this project; you can chat, and work again "
                "when it hands back",
                project_id=str(session["project_id"]),
                active_task_id=str(active["id"]),
            )

    async def assert_user_may_drive(
        self, session_id: str, *, owner_actor_id: str
    ) -> dict[str, Any]:
        """用户发 turn 前的门（F-WHEEL-02）。"""
        session = await self.repo.get_session(session_id, owner_actor_id=owner_actor_id)
        if session["wheel"] != Wheel.user:
            raise WheelHeldByOther(
                "the task runtime holds the wheel; you can watch, answer interactions or cancel",
                session_id=session_id,
                active_task_id=str(session["active_task_id"]),
            )
        await self._refuse_while_expert_works(session)
        return session

    @staticmethod
    def _stop_target_matches(session: dict, row: dict) -> bool:
        # A queued stop waits for the original ACK. Once an ACK exists the
        # current session pointer cannot supply a missing or superseded target.
        return not row["ack_count"] or (
            row["ack_count"] == 1
            and bool(row["turn_id"])
            and bool(row["accepted_thread"])
            and row["accepted_thread"] == session.get("thread_id")
            and row["accepted_command"] == str(row["command_id"])
        )

    async def interrupt_user_turn(
        self,
        session_id: str,
        owner: str,
        turn_id: str | None,
        *,
        request_id: str,
        operation_id: str,
    ) -> dict:
        async with self.repo.transaction():
            session = await self.repo.get_session(
                session_id, owner_actor_id=owner, for_update=True, visible_only=True
            )
            row = await self.repo.accepted_request(owner, request_id)
            if (
                not row
                or str(row["session_id"]) != session_id
                or session["archived_at"]
            ):
                raise NotFound("Turn request not available")
            if (
                row["ack_count"] > 1
                or (row["ack_count"] and not row["turn_id"])
                or (turn_id and turn_id != row["turn_id"])
            ):
                raise StaleStateVersion("Turn does not match the original request")
            if (
                row["operation_id"]
                and str(row["operation_id"]) == operation_id
                and turn_id != row["requested_turn"]
            ):
                raise IdempotencyConflict("Stop parameters changed")
            if row["finished"]:
                return self.stop_receipt(row)
            if not self._stop_target_matches(session, row):
                raise StaleStateVersion("The original turn has no current thread")
            if row["operation_id"]:
                return self.stop_receipt(row)
            if row["session_revision"] != session["state_version"]:
                raise StaleStateVersion("Session control changed")
            await self.assert_user_may_drive(session_id, owner_actor_id=owner)
            await self.repo.record_turn_stop(owner, request_id, operation_id, turn_id)
            cancelled = not row["ack_count"] and await self.repo.cancel_before_dispatch(
                session_id, str(row["command_id"]), request_id
            )
            # Claim and stop serialize on the command row. A worker which has already
            # committed dispatch may receive its host ID after this transaction.
            row = await self.repo.accepted_request(owner, request_id)
            assert row
            command = await self.bind_user_interrupt(session, row)
            await self.repo.append_event(
                session_id=session_id,
                kind="turn",
                event_type="turn/cancelled" if cancelled else "turn/stop_pending",
                payload={
                    "request_id": request_id,
                    "operation_id": operation_id,
                    "turn_id": row["turn_id"],
                },
            )
            return {**self.stop_receipt(row), "_wake": bool(command)}

    @staticmethod
    def stop_receipt(row: dict) -> dict:
        if row["finished"]:
            state = "finished"
        elif row["dispatch_state"] == "cancelled":
            state = "cancelled"
        elif row["interrupt_state"] == "check" or (
            not row["turn_id"] and row["dispatch_state"] == "check"
        ):
            state = "verification_required"
        else:
            state = "pending"
        return {
            "status": state,
            "request_id": row["request_id"],
            "turn_id": row["turn_id"],
            "operation_id": str(row["operation_id"]) if row["operation_id"] else None,
        }

    async def bind_user_interrupt(self, session: dict, row: dict) -> str | None:
        # Called under the session lock both at stop time and at the exact start ACK.
        if (
            not row["operation_id"]
            or row["interrupt_id"]
            or row["finished"]
            or row["session_revision"] != session["state_version"]
            or session["wheel"] != Wheel.user
            or row["dispatch_state"] == "cancelled"
            or not self._stop_target_matches(session, row)
        ):
            return None
        owner, sid = str(session["owner_actor_id"]), str(session["id"])
        selection = await self.repo.capability_runtime_by_session(sid)
        runtime = selection["runtime"] if selection else {}
        if (
            runtime.get("status") == "applied"
            and row["turn_id"]
            and runtime.get("turn_id") == row["turn_id"]
        ) or (
            runtime.get("status") == "prepared"
            and row["capability_scope"]
            and runtime.get("scope_id") == row["capability_scope"]
        ):
            await self.repo.capability_runtime(
                owner, sid, {**runtime, "status": "completed", "aborted": True}
            )
        if not row["turn_id"] or row["ack_count"] != 1 or not session["thread_id"]:
            return None
        command = await self.repo.enqueue_command(
            session_id=sid,
            sandbox_id=str(session["sandbox_id"]),
            kind="turn.interrupt",
            payload={
                "by": "user",
                "request_id": row["request_id"],
                "turn_id": row["turn_id"],
                "operation_id": str(row["operation_id"]),
                "thread_id": row["accepted_thread"],
                "session_revision": row["session_revision"],
            },
        )
        await self.repo.bind_interrupt(owner, row["request_id"], command)
        return command

    async def assert_runtime_may_drive(
        self, session_id: str, *, task_id: str
    ) -> dict[str, Any]:
        session = await self.repo.get_session(session_id)
        if (
            session["wheel"] != Wheel.runtime
            or str(session["active_task_id"]) != task_id
        ):
            raise WheelHeldByOther("the user holds the wheel", session_id=session_id)
        return session

    async def preview_turn_models(
        self,
        owner: str,
        *,
        session_id: str | None = None,
        kind: TurnScene | None = None,
        project_id: str | None = None,
    ) -> TurnPreview:
        async with self.repo.transaction():
            session = None
            if session_id is not None:
                if kind or project_id:
                    raise ConversationChangeRefused("Use the original conversation")
                session = await self.repo.get_session(
                    session_id, owner_actor_id=owner, visible_only=True
                )
                if session["archived_at"]:
                    raise NotFound("Conversation unavailable")
                kind = session["kind"]
                if kind not in ("chat", "work", "expert"):
                    raise ConversationChangeRefused("Unknown conversation kind")
                project_id = (
                    str(session["project_id"]) if session["project_id"] else None
                )
                sandbox = await self.repo.get_sandbox(
                    str(session["sandbox_id"]), owner_actor_id=owner
                )
            else:
                if kind not in ("chat", "work"):
                    raise ConversationChangeRefused("Choose chat or work")
                sandbox = await self.start_sandbox(owner)
            if not sandbox or sandbox["status"] not in ("ready", "registered"):
                raise NoSandbox("The original sandbox is unavailable")
            await self._start_project(
                owner, ConversationKind(kind), project_id, session=session
            )
            choices = await turn_models(
                self.repo,
                owner,
                sandbox,
                kind=kind,
                project_id=project_id,
                session=session,
            )
            return choices.summary(kind)

    async def lookup_turn(self, owner: str, request_id: str) -> dict:
        async with self.repo.transaction():
            row = await self.repo.accepted_request(owner, request_id)
            if row is None:
                raise NotFound("Turn request not found")
            session = await self.repo.get_session(
                str(row["session_id"]), owner_actor_id=owner, visible_only=True
            )
            if session["archived_at"]:
                raise NotFound("Turn request not available")
            return self._turn_receipt(row, progress=True)

    @staticmethod
    def _turn_receipt(row: dict, *, progress: bool = False) -> dict:
        # Submission receipts stay immutable. Only the status read includes later host evidence.
        turn_id = row.get("turn_id") if progress and row.get("ack_count") == 1 else None
        if not progress:
            status = "accepted"
        elif row.get("dispatch_state") == "cancelled":
            status = "cancelled"
        elif row.get("dispatch_state") == "check" and not turn_id:
            status = "verification_required"
        elif row.get("project_hold") and not row.get("ack_count"):
            status = "project_hold"
        elif row.get("device_hold") and not row.get("ack_count"):
            status = "device_hold"
        elif row.get("version_hold") and not row.get("ack_count"):
            status = "version_hold"
        elif (
            turn_id
            and not row.get("finished")
            and row.get("accepted_thread") != row.get("current_thread")
        ):
            turn_id = None
            status = "verification_required"
        elif turn_id:
            status = "finished" if row.get("finished") else "started"
        elif row.get("ack_count") or row.get("command_status") not in (
            "pending",
            "claimed",
        ):
            status = "verification_required"
        else:
            status = "accepted"
        return {
            "request_id": row["request_id"],
            **(
                {"blocking_session": str(row["blocking_session"])}
                if status == "project_hold" and row.get("blocking_session")
                else {}
            ),
            "entry": row["entry"],
            "session_id": str(row["session_id"]),
            "session_revision": row["session_revision"],
            "kind": row["kind"],
            "project_id": str(row["project_id"]) if row["project_id"] else None,
            "command_id": str(row["command_id"]),
            "cursor": row["cursor"],
            "status": status,
            "turn_id": turn_id,
        }

    async def accept_user_turn(
        self,
        session_id: str | None,
        owner: str,
        text: str,
        request_id: str,
        *,
        first_kind: str | None = None,
        project_id: str | None = None,
        expected_revision: int | None = None,
        model_choice: TurnChoice,
        resources: MessageResources = MessageResources(mode="session"),
    ) -> tuple[dict, dict]:
        """One user message, one dispatch. A retry never allocates a second session."""
        first = session_id is None
        if (first and first_kind not in ("chat", "work")) or (
            not first and (first_kind or project_id)
        ):
            raise ConversationChangeRefused("Invalid first turn entry")
        entry = "first" if first else "followup"
        identity = [entry, first_kind, project_id, session_id, expected_revision, text]
        identity.append(model_choice.model_dump(mode="json"))
        identity.append(resources.model_dump(mode="json"))
        fingerprint = digest(identity)
        async with self.repo.transaction():
            await self.repo.lock_turn_request(owner, request_id)
            original = await self.repo.accepted_request(owner, request_id)
            if original:
                if original["request_digest"] != fingerprint:
                    raise IdempotencyConflict("Turn request parameters changed")
                existing = await self.repo.get_session(
                    str(original["session_id"]), owner_actor_id=owner, visible_only=True
                )
                if existing["archived_at"]:
                    raise NotFound("Turn request not available")
                return existing, {**self._turn_receipt(original), "_replay": True}
            await self.repo.lock_preferences(owner)
            if session_id is None:
                assert first_kind is not None
                made = await self.start(
                    owner_actor_id=owner, kind=first_kind, project_id=project_id
                )
                session_id = str(made["session_id"])
            session = await self.repo.get_session(
                session_id, owner_actor_id=owner, for_update=True
            )
            if (
                expected_revision is not None
                and expected_revision != session["state_version"]
            ):
                raise StaleStateVersion(
                    "The conversation changed. Reload the original session."
                )
            await self.assert_user_may_drive(session_id, owner_actor_id=owner)
            await self.repo.require_clear_dispatch(session_id)
            if session["archived_at"]:
                raise NotFound("session unavailable")
            await self._start_project(
                owner,
                ConversationKind(session["kind"]),
                str(session["project_id"])
                if session["project_id"] is not None
                else None,
                session=session,
            )
            sandbox = await self.repo.get_sandbox(
                str(session["sandbox_id"]), owner_actor_id=owner, for_update=True
            )
            if sandbox["status"] not in ("registered", "ready"):
                raise NoSandbox("the original sandbox is unavailable")
            choices = await turn_models(
                self.repo,
                owner,
                sandbox,
                kind=session["kind"],
                project_id=str(session["project_id"])
                if session["project_id"]
                else None,
                session=None if first else session,
            )
            if model_choice.platform_budget.scene != session["kind"]:
                raise ConversationChangeRefused(
                    "Confirm the cap for this conversation type"
                )
            connection, revision = choices.resolve(model_choice)
            if connection and not await self.repo.lock_active_credential(
                owner, str(connection.credential_id)
            ):
                raise StaleStateVersion("Model connection unavailable")
            assignment = (
                collaboration_runtime.runtime.admit_conversation(
                    session["agent_target"],
                    ai_role=INTERACTOR,
                    rules=await self.repo.collaboration_rules(owner),
                )
                .bind_turn(
                    connection,
                    source="turn"
                    if model_choice.selected
                    else "personal"
                    if choices.personal
                    else "default",
                    revision=revision,
                    basis=choices.basis,
                    platform_budget=model_choice.platform_budget,
                    sandbox_revision=str(sandbox["provision_revision"]),
                )
                .record()
            )
            selection = await self.repo.capability_selection(
                owner, session_id, lock=True
            )
            if not selection["detail"]:
                selection = await self.repo.capability_save_selection(
                    owner,
                    session_id,
                    selection["revision"],
                    {"tools": [], "skills": [], "purpose": "", "bindings": {}},
                )
            return await self.queue_round(
                session,
                owner,
                text,
                request_id,
                assignment,
                entry,
                fingerprint,
                resources=resources.bind(selection, first=first),
            )

    async def queue_round(
        self,
        session: dict,
        owner: str,
        text: str,
        request_id: str,
        assignment: dict,
        entry: str,
        fingerprint: str,
        *,
        resources: dict[str, Any] | None = None,
        operation_need: str | None = None,
    ) -> tuple[dict, dict]:
        """The caller holds the original session and has admitted this exact new round."""
        session_id = str(session["id"])
        payload = {
            "text": text,
            "request_id": request_id,
            "by": "user",
            "agent_dispatch": assignment,
        }
        if operation_need:
            payload["operation_need"] = operation_need
        elif resources is not None:
            payload["resources"] = resources
        else:
            raise StaleStateVersion("Turn resource selection missing")
        command = await self.repo.enqueue_command(
            session_id=session_id,
            sandbox_id=str(session["sandbox_id"]),
            kind="turn.start",
            payload=payload,
        )
        await self.repo.touch_session(session_id)
        if not operation_need:
            await self.repo.set_session_title_if_empty(session_id, default_title(text))
        event = await self.repo.append_event(
            session_id=session_id,
            kind="turn",
            event_type="turn/requested",
            payload={**payload, "command_id": command},
        )
        record = {
            "owner": owner,
            "request_id": request_id,
            "request_digest": fingerprint,
            "entry": entry,
            "session_id": session_id,
            "session_revision": session["state_version"],
            "kind": session["kind"],
            "project_id": session.get("project_id"),
            "cursor": event["cursor"],
            "command_id": command,
        }
        await self.repo.record_turn_request(record)
        return session, self._turn_receipt(record)

    async def usage(self, session_id: str, *, owner_actor_id: str) -> dict[str, Any]:
        """这段对话到现在用了多少、花了多少（估算）。"""
        await self.repo.get_session(session_id, owner_actor_id=owner_actor_id)
        scope = await self.repo.browser_event_scope(
            session_id, owner_actor_id=owner_actor_id
        )
        events = await self.repo.list_record_events(
            session_id=session_id, types=("thread/tokenUsage/updated",)
        )
        meters = await self.repo.usage_origins(owner_actor_id, session_id=session_id)
        receipts = [
            receipt.model_dump(mode="json")
            for row in meters
            if (receipt := verified_receipt(row))
        ]
        if scope != await self.repo.browser_event_scope(
            session_id, owner_actor_id=owner_actor_id
        ):
            raise StaleStateVersion("Conversation access changed")
        return {
            **conversation_usage(events),
            "receipts": receipts,
            "pending_receipts": len(meters) - len(receipts),
        }

    async def view(self, session_id: str, *, owner_actor_id: str) -> dict[str, Any]:
        s = await self.repo.get_session(session_id, owner_actor_id=owner_actor_id)
        pending = await self.repo.list_interactions(
            session_id=session_id, status="pending"
        )
        from app.domain.workbench.native_approval import visible_prompt

        for item in pending:
            item["prompt"] = visible_prompt(item)
        for d in (s, *pending):
            for k, v in list(d.items()):
                if hasattr(v, "hex") and not isinstance(v, (bytes, str)):
                    d[k] = str(v)
            d.pop("token_hash", None)
        return {"session": s, "pending_interactions": pending}
