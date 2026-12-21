from types import SimpleNamespace
from uuid import uuid4

from app.application.workbench import program_controls as controls
from app.domain.workbench.formal_method_admission_generated import ProgramDraftInventory
from app.domain.workbench.program_controls import ProgramChange, ProgramTarget


async def empty_workshop(target):
    return ProgramDraftInventory(total=0, fingerprint="a" * 64)


async def command_for(repo, owner, target, action):
    shown = await controls.preview(repo, owner, target, workshop=empty_workshop)
    return ProgramChange(
        **target.model_dump(),
        action=action,
        operation_id=uuid4(),
        revision=shown.revision,
        impact_digest=shown.impact_digest,
    )


async def withdraw(repo, owner, source_id, version, digest):
    target = ProgramTarget(source_id=source_id, version=version, digest=digest)
    cmd = await command_for(repo, owner, target, "withdraw")
    return await controls.change(
        SimpleNamespace(repo=repo), owner, cmd, workshop=empty_workshop
    )
