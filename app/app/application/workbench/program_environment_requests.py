"""Submit or recheck a preparation request for a fixed program environment."""

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.registry_sources import (
    ProgramEnvironmentRequestCommand,
    SourceRevision,
)
from app.domain.workbench.source_tasks import supports_program_environment


async def _program(repo, owner, source_id, version, source_digest):
    row = await repo.direct_revision(owner, source_id, version, source_digest)
    source = SourceRevision.from_row(row)
    if source.kind != "script" or source.program_contract is None:
        raise CapabilityError("Only a registered program has an environment")
    return source, supports_program_environment(source.program_contract.environment)


async def submit(svc, owner, command: ProgramEnvironmentRequestCommand):
    async with svc.repo.transaction():
        source, supported = await _program(
            svc.repo, owner, command.source_id, command.version, command.digest
        )
        if supported:
            raise CapabilityError("This program already uses the available environment")
        return await svc.repo.submit_program_environment_request(
            owner, command.operation_id, source
        )


async def get_for_revision(svc, owner, source_id, version, source_digest):
    _, supported = await _program(svc.repo, owner, source_id, version, source_digest)
    request = await svc.repo.program_environment_request_for_revision(
        owner, source_id, version, source_digest
    )
    return {"supported": supported, "request": request}
