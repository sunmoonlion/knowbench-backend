"""Local availability comes from the selected owner's device, never a listing."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from app.application.ports.oauth import PageRecorder
from app.application.workbench.agent_service import inspect_link
from app.domain.workbench.capabilities import CapabilityError, PairedTarget
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.tool_operations import McpOperation

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def discover(
    svc: Capabilities,
    owner: str,
    operations: Sequence[McpOperation],
    target: dict[str, Any],
    *,
    record_page: PageRecorder | None = None,
) -> list[dict[str, Any]]:
    if not svc.link_service:
        raise CapabilityError("The paired device service is not configured")
    choice = PairedTarget.model_validate(target)
    selected = [
        (op.tool_name, op.local)
        for op in operations
        if op.location == choice.location and op.local
    ]
    if not selected:
        raise CapabilityError("No reviewed local operation at this location")
    try:
        report = await inspect_link(
            svc.repo,
            svc.link_service,
            owner,
            str(choice.environment_id),
            str(choice.device_id),
        )
    except WorkbenchError as exc:
        raise CapabilityError("Link inspection unavailable for this device") from exc
    if report["status"] != "inspected" or not report.get(
        choice.location.removeprefix("local_")
    ):
        raise CapabilityError("The selected device cannot perform this operation")
    tools = [binding.descriptor(name) for name, binding in selected]
    if record_page:
        await record_page(1, tools, None)
    return tools
