"""Versioned UI inspection on the paired Link service stream.

This report permits no input, and is not an operation grant. A later run must
check its own target and fresh capabilities before requesting local approval.
"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

PROTOCOL = "link-ui/v1"
DRIVER = "0.76.8"
MCP = "2025-06-18"
# trycua/cua, cua-driver-rs-v0.76.8, windows-x86_64.zip. Pin the extracted
# binaries as well as the release. Only the inspected driver may be launched.
ARCHIVE = "fb8b99777d09eb85fea34438cb4ce66ebb09f21176404080b696f984d25e0c09"
FILES = {
    "cua-driver.exe": "eba788d346fbc61325d14f4b4bdc772b65a5a26683687008e7baa8599ef64503",
    "cua-driver-uia.exe": "5b15e7dd6179b5e61ef7f0df3dd43677561d66768240a9c35f21cd6b75800775",
    "cua_driver_sdk.dll": "8b00d7e43d37886dba165be7b16ac3d6038f3e7e3b29020340c61372d0c83af7",
    "cua_driver_node_runtime.node": "4a06adec9375d6be7ced0f8b4995a7bb313ba2b6e9eb86362917f5347d1d6f35",
    "cua-cursor-theme.exe": "9d4bf2b341d0a34dc1af6a5aa1f446dabf25bc4d4cb435d82df93bb560820b2f",
}

# A minimum reviewed surface, never the complete list of callable tools.
COMMON = {
    "start_session": ["session"],
    "end_session": ["session"],
    "list_windows": ["session", "pid"],
}
# A standalone browser cannot be bound safely from a PID alone. This exact
# profile is started locally only after a separate user decision.
PREPARE = {"allow_launch": True, "profile": {"mode": "isolated_new"}}
BROWSER = {
    "browser_prepare": ["session", *PREPARE],
    "get_browser_state": [
        "session",
        "pid",
        "window_id",
        "target_id",
        "tab_id",
        "include_screenshot",
        "snapshot_format",
    ],
    "browser_click": ["session", "target_id", "tab_id", "ref"],
    "browser_type": ["session", "target_id", "tab_id", "ref", "text", "replace"],
}
DESKTOP = {
    "get_window_state": [
        "session",
        "pid",
        "window_id",
        "include_screenshot",
        "include_accessibility_tree",
        "tree_format",
    ],
    "click": ["session", "pid", "window_id", "element_token", "ui_tree_revision"],
    "type_text": [
        "session",
        "pid",
        "window_id",
        "element_token",
        "ui_tree_revision",
        "text",
    ],
}
TOOLS = {**COMMON, **BROWSER, **DESKTOP}
# Only these structured views can supply a scoped control without a screenshot.
VIEWS = {
    "get_browser_state": {
        "snapshot_format": "semantic_v2",
        "include_screenshot": False,
    },
    "get_window_state": {
        "tree_format": "elements",
        "include_screenshot": False,
        "include_accessibility_tree": True,
    },
}
FIELD_TYPES = {
    "allow_launch": "boolean",
    "profile": "object",
    **dict.fromkeys(
        [
            "session",
            "target_id",
            "tab_id",
            "snapshot_format",
            "tree_format",
            "ref",
            "text",
            "element_token",
        ],
        "string",
    ),
    **dict.fromkeys(["pid", "window_id", "ui_tree_revision"], "integer"),
    **dict.fromkeys(
        ["include_screenshot", "include_accessibility_tree", "replace"], "boolean"
    ),
}


class Inspection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    protocol: Literal["link-ui/v1"]
    device_id: str = Field(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    )
    challenge: str = Field(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    )


class NotInspected(Inspection):
    status: Literal["unsupported", "missing", "unverified", "unavailable", "busy"]


def require_driver(version: str, binary: str) -> None:
    if version != DRIVER or binary != FILES["cua-driver.exe"]:
        raise ValueError("Unexpected Link driver build")


class Inspected(Inspection):
    readback: Literal["scalar-and-manifest/v1"]
    transfer: Literal["picked-original/v1"]
    status: Literal["inspected"]
    driver: Literal["cua-driver"]
    version: str = Field(min_length=1, max_length=32)
    binary: str = Field(pattern=r"^[0-9a-f]{64}$")
    mcp: str = Field(min_length=1, max_length=16)
    tools: list[str] = Field(max_length=len(TOOLS))

    @model_validator(mode="after")
    def reviewed(self):
        require_driver(self.version, self.binary)
        if (
            self.mcp != MCP
            or len(set(self.tools)) != len(self.tools)
            or set(self.tools) - TOOLS.keys()
        ):
            raise ValueError("Unexpected Link driver report")
        return self


REPORT = TypeAdapter(Inspected | NotInspected)


def inspect_request(device: str, challenge: UUID) -> Inspection:
    return Inspection(protocol=PROTOCOL, device_id=device, challenge=str(challenge))


def inspect_receipt(request: Inspection, raw: object) -> dict:
    report = REPORT.validate_python(raw)
    if report.device_id != request.device_id or report.challenge != request.challenge:
        raise ValueError("This receipt is for a different device or request")
    if isinstance(report, NotInspected):
        return {"status": report.status}
    tools = set(report.tools)
    return {
        "status": report.status,
        "driver": report.driver,
        "version": report.version,
        "browser": COMMON.keys() <= tools and BROWSER.keys() <= tools,
        "desktop": COMMON.keys() <= tools and DESKTOP.keys() <= tools,
    }
