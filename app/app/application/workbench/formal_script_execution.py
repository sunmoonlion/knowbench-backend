"""Dispatch one approved formal script with its pinned inputs and resource scope."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.application.workbench import (
    script_preparation,
    script_stops,
)
from app.application.workbench.metered_script_receipts import missing_receipt
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_adapter import check_program_caller
from app.domain.workbench.formal_execution import (
    FormalTaskSnapshot,
    dependency_for_step,
    execution_steps,
    host_snapshot,
)
from app.domain.workbench.program_execution import (
    approved_program_image,
    program_input,
)
from app.domain.workbench.skill_execution import method_script_input

if TYPE_CHECKING:
    from app.application.workbench.capabilities import Capabilities


async def dispatch(
    svc: Capabilities,
    owner: str,
    call: dict[str, Any],
    intent: dict[str, Any],
    asset: dict[str, Any] | None,
) -> None:
    repo = svc.repo
    host = intent["formal_host"]

    async def build() -> dict[str, Any]:
        await svc.delivery.initial_send(owner, call, intent)
        async with repo.transaction():
            task = await repo.get_task(host["task_id"], owner_actor_id=owner)
            snapshot = host_snapshot(task)
            from app.domain.workbench.ordinary_expert import ConsumerPlan

            draft = snapshot.draft
            bound_source = None
            leaf = None
            if snapshot.dependencies:
                from app.domain.workbench.formal_execution import execution_slot

                step = execution_steps(snapshot)[int(task["current_step"])]
                leaf = dependency_for_step(snapshot, step)
                draft = leaf.draft
                slot = execution_slot(snapshot, int(task["current_step"]))
                bound_source = (
                    snapshot.execution_source(leaf, slot)
                    if isinstance(snapshot, ConsumerPlan)
                    else snapshot.execution_source(leaf)
                )
            source = bound_source or draft.source
            source_owner = owner
            if isinstance(snapshot, ConsumerPlan) and leaf is not None:
                (
                    source_owner,
                    _,
                    source,
                ) = await svc.formal_sources.registry.leaf_source_authority(
                    owner,
                    None,
                    snapshot.reference,
                    leaf.reference,
                    source,
                    temporary=snapshot.temporary,
                )
            if source is not None and source.kind == "registered_script":
                revision = await svc.formal_sources.registry.read_direct_source(
                    source_owner, source
                )
                check_program_caller(draft, revision)
                files = []
                if isinstance(snapshot, FormalTaskSnapshot) and snapshot.originals:
                    from app.application.workbench.program_inbox import inputs
                    from app.domain.workbench.program_extraction import program_trace

                    program_trace(snapshot, intent)
                    files = await inputs(svc, owner, task["id"], snapshot.originals)
                return program_input(
                    revision,
                    intent["arguments"],
                    approved_program_image(intent),
                    originals=files,
                    entry_key=source.entry,
                )
            else:
                if asset is None:
                    raise CapabilityError("Script package is unavailable")
                resources = await repo.skill_package_files(source_owner, asset["id"])
                return method_script_input(
                    asset,
                    draft,
                    intent["arguments"],
                    resources,
                    bound_source=bound_source,
                )

    async def recheck() -> None:
        await svc.delivery.check_before_send(owner, call, intent)

    async def uncertain() -> None:
        if await missing_receipt(svc, call, stopping=True):
            await script_stops.signal_stop(svc, owner, call)

    await script_preparation.launch(
        svc, owner, call, build=build, recheck=recheck, uncertain=uncertain
    )
