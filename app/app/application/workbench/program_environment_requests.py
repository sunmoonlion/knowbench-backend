"""Submit or recheck a preparation request for a fixed program environment."""

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.registry_sources import ProgramEnvironmentRequestCommand


async def submit(svc, owner, command: ProgramEnvironmentRequestCommand):
    async with svc.repo.transaction():
        required, _ = await svc.repo.program_environment(
            owner,
            command.source_id,
            command.version,
            command.digest,
            for_submission=True,
        )
        if required.is_baseline():
            raise CapabilityError("This program already uses the available environment")
        return await svc.repo.submit_program_environment_request(
            owner, command, required
        )


async def get_for_revision(svc, owner, source_id, version, source_digest):
    required, request = await svc.repo.program_environment(
        owner, source_id, version, source_digest
    )
    return {"supported": required.is_baseline(), "request": request}
