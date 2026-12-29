"""Only the creator can reserve and send. Recovery reads the original result."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Sequence
from uuid import UUID

from app.application.dto import environment_review as dto
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.ports.environments import (
    BuildCheck,
    BuildStore,
    CheckExecutor,
    CurrentStaff,
)
from app.domain.security import Principal
from app.domain.workbench.capabilities import (
    CapabilityError,
    ScriptNotProvisioned,
    digest,
)
from app.domain.workbench.environment_checks import (
    OPERATIONS,
    BuildGrant,
    failure,
    probe,
)
from app.domain.workbench.environment_review import staff_id
from app.domain.workbench.registry_sources import ProgramEnvironment
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ScriptResult,
)

logger = logging.getLogger(__name__)


def executor_key(executor: CheckExecutor) -> str:
    return executor.target.key


class BuildDesk:
    def __init__(
        self,
        repo: BuildStore,
        staff: Principal,
        grants: Sequence[BuildGrant],
        executor: CheckExecutor | None,
    ) -> None:
        who = staff_id(staff, OPERATIONS)
        if not who:
            raise ForbiddenError()
        self.who = who
        self.staff = staff
        self.repo = repo
        self.executor = executor
        self.grants = {g.key(): g for g in grants if g.active(who)}

    async def page(self) -> list[dto.Build]:
        if not self.grants:
            return []
        jobs = await self.repo.jobs(
            [g.requirements_digest for g in self.grants.values()]
        )
        return [
            dto.Build(
                preparation_id=job.id,
                environment=ProgramEnvironment.model_validate(job.requirements),
                grant_digest=key,
                image=grant.image,
                expires_at=grant.expires_at,
                latest=dto.CheckStatus.model_validate(job, from_attributes=True)
                if job.check_id
                else None,
            )
            for job in jobs
            for key, grant in self.grants.items()
            if grant.active(self.who) and grant.matches(job)
        ]

    async def receipt(self, operation: UUID) -> dto.CheckReceipt:
        row = await self.repo.receipt(self.who, operation)
        if not row:
            raise NotFoundError()
        return dto.CheckReceipt.model_validate(row, from_attributes=True)

    async def authorize(self, current: CurrentStaff, grant: BuildGrant) -> None:
        if (
            await current() != self.staff
            or staff_id(self.staff, OPERATIONS) != self.who
            or not grant.active(self.who)
        ):
            raise ForbiddenError(code="assignment_changed")

    async def check(
        self, preparation: UUID, body: dto.Check, current: CurrentStaff
    ) -> dto.CheckReceipt:
        async with self.repo.transaction():
            prior = await self.repo.receipt(self.who, body.operation_id, lock=True)
            if prior:
                if (
                    prior.preparation_id != preparation
                    or prior.revision != body.revision
                    or prior.grant_digest != body.grant_digest
                ):
                    raise AppException("operation_mismatch", 409)
                if await current() != self.staff:
                    raise ForbiddenError(code="assignment_changed")
                return dto.CheckReceipt.model_validate(prior, from_attributes=True)
            grant = self.grants.get(body.grant_digest)
            if not grant:
                raise ForbiddenError()
            if not self.executor:
                raise AppException("executor_unavailable", 409)
            job = await self.repo.lock_job(preparation, grant.requirements_digest)
            if not job or not grant.matches(job):
                raise NotFoundError()
            if (
                job.state not in (None, "failed")
                or (job.revision or 0) + 1 != body.revision
            ):
                raise AppException("request_changed", 409)
            challenge = secrets.token_hex(32)
            package = probe(grant.image, challenge)
            await self.authorize(current, grant)
            check = await self.repo.reserve(
                self.who, body, job, grant.image, executor_key(self.executor), challenge
            )
        try:
            await self.authorize(current, grant)
        except ForbiddenError:
            await self.repo.finish(check, not_created="authorization_changed")
            raise
        try:
            await self.executor.prepare(str(job.id), str(check.id), package)
        except ScriptNotProvisioned as exc:
            await self.repo.finish(check, not_created=exc.stage)
        except (OSError, CapabilityError, ValueError):
            # A transport failure does not prove there was no allocation.
            await self.repo.defer(check.id, 5)
        else:
            try:
                await self.authorize(current, grant)
                if executor_key(self.executor) != check.executor_digest:
                    raise CapabilityError("Environment check executor changed")
                await self.executor.start(str(job.id), str(check.id), package)
            except ForbiddenError:
                raise
            except (OSError, CapabilityError, ValueError):
                logger.warning("Environment input unconfirmed check=%s", check.id)
            finally:
                await self.repo.defer(check.id, 1)
        return await self.receipt(body.operation_id)


async def reconcile(
    repo: BuildStore, executor: CheckExecutor | None, check: BuildCheck
) -> None:
    """An absent Job before a terminal receipt does not prove failure."""
    if executor is None or check.executor_digest != executor_key(executor):
        return
    key = (str(check.preparation_id), str(check.id))
    if check.state == "checking":
        status = (await executor.status(*key)).for_run(check.id, check.executor_digest)
        if status.state in ("running", "absent"):
            await repo.defer(check.id, 3 if status.state == "running" else 60)
            return
        meter = await executor.usage(*key)
        if (
            meter.run_id != check.id
            or meter.executor_digest != check.executor_digest
            or meter.unit != "container_second"
        ):
            return
        result = ScriptResult.model_validate(status.result) if status.result else None
        if meter.state == "ended":
            reason = (
                failure(
                    result,
                    ProgramImage.model_validate(check.image),
                    check.challenge,
                )
                if result
                else "worker_failed"
            )
        elif meter.state == "not_started" and status.state == "failed":
            reason = "container_not_started"
        else:
            return
        evidence: dict[str, object] = {"meter": meter.model_dump(mode="json")}
        if result:
            evidence["result_digest"] = digest(result.model_dump(mode="json"))
            if result.environment:
                evidence["environment"] = result.environment.model_dump(mode="json")
        measured = await repo.measured(check.id, evidence, reason)
        if measured is None:
            return
        check = measured
    if check.state == "cleaning":
        # The evidence is durable before the first attempt to release the slot.
        if (await executor.status(*key)).for_run(
            check.id, check.executor_digest
        ).state != "absent":
            await executor.cancel(*key)
            if (await executor.status(*key)).for_run(
                check.id, check.executor_digest
            ).state != "absent":
                await repo.defer(check.id, 5)
                return
        await repo.finish(check)
