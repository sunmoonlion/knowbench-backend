"""Build native policy only from the approved operation and its execution context."""

from dataclasses import dataclass
from typing import Any

from app.domain.workbench.projects import (
    HANDS_ON,
    TOOL_OUTPUT_TOKENS,
    ConversationKind,
    ExecutionScene,
    Mode,
    approval_policy,
    mode_of,
)


@dataclass(frozen=True)
class TurnAccess:
    kind: ConversationKind | str = "chat"
    directory: str | None = None
    environment_key: str | None = None
    environment_online: bool = False
    approval: str | None = None
    scene: ExecutionScene = ExecutionScene.CONVERSATION
    test_round: bool = False
    model: str | None = None

    def without_device(self) -> "TurnAccess":
        return TurnAccess(model=self.model)

    def parameters(self) -> dict[str, Any]:
        data = turn_settings(
            self.kind,
            directory=self.directory,
            environment_key=self.environment_key,
            environment_online=self.environment_online,
            approval=self.approval,
            scene=self.scene,
            test_round=self.test_round,
        )
        if self.model:
            data["model"] = self.model
        return data


THREAD_CONFIG: dict[str, Any] = {
    "tool_output_token_limit": TOOL_OUTPUT_TOKENS,
    "features.multi_agent": False,
    "features.goals": False,
    # 让模型能在一轮中间问人（request_user_input → 提问卡，approval.md「Codex 反过来问用户」）。
    "features.default_mode_request_user_input": True,
}


def orchestrator_cwd(directory: str | None) -> str | None:
    """顶层 `cwd` 只在执行端也是 POSIX 路径时才发。

    app-server 在沙箱（Linux）里把顶层 `cwd` 当成它自己的本地路径解析：Windows 机器上的
    `C:\\Users\\…` 不是 POSIX 绝对路径，会被拼成 `/data/C:\\Users\\…`，权限里随之多出一条
    解析不了的路径，Windows 代理把命令全拒了（2026-10-07 luna 联调查出）。执行端的目录由
    `environments[].cwd` 带过去，那一项按「POSIX 或 Windows 绝对路径」各自解析，不靠顶层。
    """
    if directory is None or not directory.startswith("/"):
        return None
    return directory


def _top_cwd(directory: str | None) -> dict[str, str]:
    cwd = orchestrator_cwd(directory)
    return {"cwd": cwd} if cwd else {}


def turn_settings(
    kind: ConversationKind | str,
    *,
    directory: str | None,
    environment_key: str | None,
    environment_online: bool,
    approval: str | None,
    scene: ExecutionScene = ExecutionScene.CONVERSATION,
    test_round: bool = False,
) -> dict[str, Any]:
    """这一轮发给 Codex 的四样：执行环境、目录、沙箱策略、审批。每一轮都带全。

    同一条线上可以先聊天、再工作、再交给专家，所以不能指望上一轮留下的设置：
    这一轮是什么，就明明白白发什么。页面传来的设置一概不用（F-PROJ-03）。

    test_round：分身测试的一轮。平台电脑（原测试电脑）上整个 Pod 共用 /tmp，上一次测试写的下一次读得到、
    写满还会被驱逐（Fable 评审 P2-14），所以 /tmp 不给写，临时文件只写 TMPDIR：平台电脑把
    它设到 `<工作区>/runs/.tmp`，开测前随别的目录一起清掉、再建。TMPDIR 照旧可写，没改
    TMPDIR 的电脑上它还是 /tmp，行为不变。
    """
    mode = mode_of(
        kind,
        directory=directory,
        environment_key=environment_key,
        environment_online=environment_online,
        scene=scene,
    )
    if mode in (Mode.WORK, Mode.EXPERT):
        return {
            "environments": [{"environmentId": environment_key, "cwd": directory}],
            **_top_cwd(directory),
            "sandboxPolicy": {
                "type": "workspaceWrite",
                "writableRoots": [],
                "networkAccess": False,
                **(
                    {"excludeSlashTmp": True, "excludeTmpdirEnvVar": False}
                    if test_round
                    else {}
                ),
            },
            "approvalPolicy": approval_policy(approval),
        }
    # 聊天：只读，越出只读的动作直接被拒，不问用户
    settings: dict[str, Any] = {
        "environments": [],
        "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
        "approvalPolicy": "never",
    }
    if mode is Mode.CHAT_IN_PROJECT:
        settings["environments"] = [
            {"environmentId": environment_key, "cwd": directory}
        ]
        settings.update(_top_cwd(directory))
    return settings


def thread_settings(
    kind: ConversationKind | str,
    *,
    directory: str | None,
    environment_key: str | None,
    approval: str | None,
    model: str | None = None,
) -> dict[str, Any]:
    """起一条线时的设置。之后每一轮还会各自带全，这里只是让线一开始就是对的。"""
    kind = ConversationKind(kind)
    in_project = directory is not None and environment_key is not None
    if kind in HANDS_ON and not in_project:
        raise ValueError("work and expert need a project")
    settings: dict[str, Any] = {
        "environments": (
            [{"environmentId": environment_key, "cwd": directory}] if in_project else []
        ),
        "sandbox": "workspace-write" if kind in HANDS_ON else "read-only",
        "approvalPolicy": (approval_policy(approval) if kind in HANDS_ON else "never"),
    }
    settings["config"] = dict(THREAD_CONFIG)
    if in_project:
        settings.update(_top_cwd(directory))
    if model:
        settings["model"] = model
    return settings
