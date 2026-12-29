"""Allow only operations and experimental fields used by this connection."""

from app.domain.workbench.engine_release import EXPERIMENTAL

# Top-level parameters exposed by our adapter. Never forward arbitrary options
# (including environment/add or provider fallback) from business commands.
_SESSION = {
    "thread/start": {
        "model",
        "modelProvider",
        "approvalPolicy",
        "sandbox",
        "config",
        "cwd",
    },
    "thread/resume": {"threadId", "config", "model"},
    "thread/unsubscribe": {"threadId"},
    "thread/read": {"threadId", "includeTurns"},
    "thread/inject_items": {"threadId", "items"},
    "mcpServerStatus/list": {"cursor", "threadId", "limit", "detail"},
    "experimentalFeature/list": set(),
    "config/read": set(),
    "turn/start": {
        "threadId",
        "input",
        "clientUserMessageId",
        "cwd",
        "model",
        "sandboxPolicy",
        "approvalPolicy",
    },
    "turn/interrupt": {"threadId", "turnId"},
    "turn/steer": {"threadId", "input", "expectedTurnId"},
    "environment/info": {"environmentId"},
    "environment/status": {"environmentId"},
}
_INSTRUCTION = {
    "thread/start": {
        "cwd",
        "ephemeral",
        "sandbox",
        "approvalPolicy",
        "model",
        "modelProvider",
        "baseInstructions",
    },
    "turn/start": {"threadId", "input", "outputSchema"},
}
_INITIALIZE = {"initialize": {"clientInfo", "capabilities"}}


def require_request(method: str, params: dict, *, worker: bool, history: bool) -> None:
    if method == "initialize":
        allowed = _INITIALIZE
        if params.get("capabilities") != {"experimentalApi": not history}:
            raise ValueError("Incorrect engine connection profile")
    elif history:
        allowed = (
            {"thread/turns/list": {"threadId", "limit", "itemsView"}}
            if worker
            else {"thread/read": _SESSION["thread/read"]}
        )
    else:
        allowed = _INSTRUCTION if worker else _SESSION
    keys = allowed.get(method)
    if keys is None:
        raise ValueError("Operation outside engine connection profile")
    if (
        method in {"environment/info", "environment/status"}
        and method not in EXPERIMENTAL
    ):
        raise ValueError("Environment control not approved")
    if set(params) - keys - set(EXPERIMENTAL.get(method, ())):
        raise ValueError("Parameter outside engine connection profile")
    if method == "thread/start":
        if params.get("allowProviderModelFallback") is not False:
            raise ValueError("Model route must be fixed")
        if worker:
            if (
                params.get("selectedCapabilityRoots") != []
                or params.get("dynamicTools") != []
            ):
                raise ValueError("Instruction thread cannot load tools")
        elif "dynamicTools" in params or "selectedCapabilityRoots" in params:
            raise ValueError("Session cannot specify native tools")
    if (
        worker
        and method in {"thread/start", "turn/start"}
        and params.get("environments") != []
    ):
        raise ValueError("Instruction cannot use a device")
