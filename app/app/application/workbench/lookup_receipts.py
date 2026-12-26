"""Check original browser and paired-device evidence for views and file handoff."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.agent_service import relay_target
from app.application.workbench.link_dispatch import result_for, snapshot
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.errors import NotFound
from app.domain.workbench.link_operations import Begin, LinkBinding, LocalReceipt


def web_proof(
    steps: Sequence[dict[str, Any]] | None,
) -> tuple[int, dict[str, str | None]]:
    if not steps or steps[-1]["event"] != "verified" or not steps[-1].get("proof"):
        raise NotFound("Missing page result")
    end = steps[-1]
    proof = {
        e["event"]: e.get("proof")
        for e in steps
        if e["generation"] == end["generation"] and e["step"] in (3, 4)
    }
    if not proof.get("response") or proof.get("verify") != end["proof"]:
        raise NotFound("Missing page verification")
    return end["generation"], proof


async def paired_proof(
    repo: WorkbenchStore,
    owner: str,
    call: dict[str, Any],
    intent: dict[str, Any],
    binding: LinkBinding,
    paired: dict[str, Any],
) -> tuple[Begin, str]:
    # A recorded result does not require new dispatch. Re-pairing or
    # changing the approved source still invalidates that input.
    user, device = await relay_target(
        repo, owner, paired["environment_id"], expected_device=paired["device_id"]
    )
    row = await repo.link_action(owner, call["id"])
    try:
        request = Begin.model_validate(row["request"])
        receipt = LocalReceipt.model_validate(row["receipt"])
    except ValueError:
        raise CapabilityError("Invalid Link receipt") from None
    expected = snapshot(call, intent, binding, user, device, issued=request.task.issued)
    if (
        row["control"] != "run"
        or request != expected
        or receipt.status != "completed"
        or any(
            event.stage.removesuffix("_sent") not in row["permitted"]
            for event in receipt.events
            if event.stage.endswith("_sent")
        )
        or result_for(request, receipt, intent["operation"]) != intent["result"]
    ):
        raise CapabilityError("The approved Link action changed")
    return request, digest(receipt.model_dump())
