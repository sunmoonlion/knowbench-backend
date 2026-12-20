"""Only the creator can reserve and send. Recovery reads the original result."""

import logging
import secrets

from app.application.dto import environment_review as dto
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.workbench.capabilities import ScriptNotProvisioned, digest
from app.domain.workbench.environment_checks import OPERATIONS, failure, probe
from app.domain.workbench.environment_review import staff_id
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ScriptContainerMeter,
    ScriptNotStarted,
    ScriptStatus,
)

logger = logging.getLogger(__name__)


def executor_key(executor):
    return digest(executor.url.rstrip("/"))


def fields(model, row):
    return model.model_validate({k: row[k] for k in model.model_fields})


class BuildDesk:
    def __init__(self, repo, staff, grants, executor):
        who = staff_id(staff, OPERATIONS)
        if not who:
            raise ForbiddenError()
        self.who = who
        self.staff = staff
        self.repo = repo
        self.executor = executor
        self.grants = {g.key(): g for g in grants if g.active(who)}

    async def page(self):
        if not self.grants:
            return []
        jobs = await self.repo.jobs(
            [g.requirements_digest for g in self.grants.values()]
        )
        return [
            dto.Build(
                preparation_id=job.id,
                environment=job.requirements,
                grant_digest=key,
                image=grant.image,
                expires_at=grant.expires_at,
                latest=fields(dto.CheckStatus, job) if job.check_id else None,
            )
            for job in jobs
            for key, grant in self.grants.items()
            if grant.active(self.who) and grant.matches(job)
        ]

    async def receipt(self, operation):
        row = await self.repo.receipt(self.who, operation)
        if not row:
            raise NotFoundError()
        return fields(dto.CheckReceipt, row)

    async def authorize(self, current, grant):
        if (
            await current() != self.staff
            or staff_id(self.staff, OPERATIONS) != self.who
            or not grant.active(self.who)
        ):
            raise ForbiddenError(code="assignment_changed")

    async def check(self, preparation, body, current):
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
                return fields(dto.CheckReceipt, prior)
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
            response = await self.executor.prepare(str(job.id), str(check.id), package)
        except ScriptNotProvisioned as exc:
            await self.repo.finish(check, not_created=exc.stage)
        except Exception:
            # A transport failure does not prove there was no allocation.
            await self.repo.defer(check.id, 5)
        else:
            try:
                if response.get("state") == "running":
                    await self.authorize(current, grant)
                    await self.executor.start(str(job.id), str(check.id), package)
            except ForbiddenError:
                raise
            except Exception:
                logger.warning("Environment input unconfirmed check=%s", check.id)
            finally:
                await self.repo.defer(check.id, 1)
        return await self.receipt(body.operation_id)


async def reconcile(repo, executor, check):
    """An absent Job before a terminal receipt does not prove failure."""
    if not executor or check.executor_digest != executor_key(executor):
        return
    key = (str(check.preparation_id), str(check.id))
    if check.state == "checking":
        status = ScriptStatus.model_validate(await executor.status(*key))
        if status.state in ("running", "absent"):
            await repo.defer(check.id, 3 if status.state == "running" else 60)
            return
        meter = await executor.container_meter(*key)
        if meter.run_id != check.id:
            return
        if isinstance(meter, ScriptContainerMeter) and meter.finished_at:
            reason = (
                failure(
                    status.result,
                    ProgramImage.model_validate(check.image),
                    check.challenge,
                )
                if status.result
                else "worker_failed"
            )
        elif isinstance(meter, ScriptNotStarted) and status.state == "failed":
            reason = "container_not_started"
        else:
            return
        evidence: dict[str, object] = {"meter": meter.model_dump(mode="json")}
        if status.result:
            evidence["result_digest"] = digest(status.result.model_dump(mode="json"))
            if status.result.environment:
                evidence["environment"] = status.result.environment.model_dump(
                    mode="json"
                )
        check = await repo.measured(check.id, evidence, reason)
        if not check:
            return
    if check.state == "cleaning":
        # The evidence is durable before the first attempt to release the slot.
        if (await executor.status(*key))["state"] != "absent":
            await executor.cancel(*key)
            if (await executor.status(*key))["state"] != "absent":
                await repo.defer(check.id, 5)
                return
        await repo.finish(check)
