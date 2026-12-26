"""Review one requested cloud environment. A decision cannot publish or run code."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID

from app.application.dto import environment_review as dto
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.ports.environments import (
    CurrentStaff,
    Independent,
    ReviewRequest,
    ReviewSessions,
    ReviewStore,
)
from app.domain.security import Principal
from app.domain.workbench.capabilities import digest
from app.domain.workbench.environment_checks import verified_image
from app.domain.workbench.environment_review import (
    BASELINE,
    MANAGER,
    REVIEWER,
    actions,
    reviewer_id,
)
from app.domain.workbench.registry_sources import ProgramEnvironment


def result(row: ReviewRequest) -> dto.PassedCheck | None:
    image = verified_image(row)
    if not image or row.check_id is None or row.completed_at is None:
        return None
    return dto.PassedCheck(
        check_id=row.check_id, image=image, completed_at=row.completed_at
    )


class EnvironmentDesk:
    def __init__(
        self, repo: ReviewStore, staff: Principal, independent: Independent
    ) -> None:
        self.repo = repo
        self.staff = staff
        self.independent = independent
        who = reviewer_id(staff)
        if not who:
            raise ForbiddenError()
        self.who = who
        self.role = staff.roles[0]

    def allowed(self, row: ReviewRequest) -> list[str]:
        available = actions(row.state, row.reviewer, self.who, self.role)
        if "verify" in available and not result(row):
            available.remove("verify")
        return available

    async def page(
        self,
        *,
        queue: dto.Queue,
        search: str = "",
        cursor: dto.Cursor | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 12,
    ) -> dto.Page:
        if since and until and since >= until:
            raise AppException("invalid_period")
        if self.role == MANAGER and queue == "closed":
            raise ForbiddenError()
        # Keep skipped requests out of both the results and the continuation.
        while True:
            rows = await self.repo.page(
                self.who,
                manager=self.role == MANAGER,
                queue=queue,
                search=search.strip(),
                cursor=cursor,
                since=since,
                until=until,
                limit=limit + 1,
            )
            checked = {}
            for row in rows[:limit]:
                try:
                    await self.independent(row, self.staff, "inspect")
                except ForbiddenError:
                    continue
                checked[row.id] = row.revision
            current = (
                await self.repo.current_rows(self.who, list(checked)) if checked else []
            )
            items = [
                dto.Item.model_validate(
                    dict(
                        request_id=row.id,
                        revision=row.revision,
                        state=row.state,
                        submitted_at=row.submitted_at,
                        environment=row.environment,
                        mine=row.reviewer == self.who,
                        preparation_id=row.preparation_id,
                        result=result(row) if self.role == REVIEWER else None,
                        public_reason=row.public_reason,
                        actions=self.allowed(row),
                    )
                )
                for row in current
                if row.revision == checked[row.id]
            ]
            if items or len(rows) <= limit:
                break
            last = rows[limit - 1]
            cursor = dto.Cursor(request_id=last.id, submitted_at=last.submitted_at)
        following = None
        if len(rows) > limit:
            following = dto.Cursor(
                request_id=items[-1].request_id, submitted_at=items[-1].submitted_at
            )
        return dto.Page(
            items=items,
            cursor=following,
            baseline=ProgramEnvironment.model_validate(BASELINE.model_dump()),
        )

    async def candidates(
        self, request: UUID, sessions: ReviewSessions
    ) -> list[dto.Candidate]:
        row = await self.repo.get(self.who, request)
        if not row or "transfer" not in self.allowed(row):
            raise NotFoundError()
        await self.independent(row, self.staff, "inspect")
        people = await sessions.candidates(row, self.staff, self.independent)
        current = await self.repo.get(self.who, request)
        if not current or current.revision != row.revision:
            raise AppException("request_changed", 409)
        return [dto.Candidate.model_validate(item) for item in people]

    async def receipt(
        self, operation: UUID, *, proof: str | None = None
    ) -> dto.Receipt | None:
        saved = await self.repo.receipt(self.who, operation, lock=proof is not None)
        if not saved:
            if proof is None:
                raise NotFoundError()
            return None
        if saved["role"] != self.role:
            raise NotFoundError()
        if proof is not None and proof != saved["request_digest"]:
            raise AppException("operation_mismatch", 409)
        return dto.Receipt.model_validate(
            {k: saved[k] for k in dto.Receipt.model_fields}
        )

    async def decide(
        self,
        request: UUID,
        body: dto.Review | dto.Transfer,
        *,
        peer: Callable[[UUID], Awaitable[Principal]],
        current: CurrentStaff,
    ) -> dto.Receipt:
        proof = digest([self.role, str(request), body.model_dump(mode="json")])
        async with self.repo.transaction():
            saved = await self.receipt(body.operation_id, proof=proof)
            if saved:
                if await current() != self.staff:
                    raise ForbiddenError(code="assignment_changed")
                return saved
            row = await self.repo.get(self.who, request, lock=True)
            if not row:
                raise NotFoundError()
            if row.revision != body.revision:
                raise AppException("request_changed", 409)
            if body.action not in self.allowed(row):
                raise ForbiddenError()
            reviewer, state, job = row.reviewer, row.state, row.preparation_id
            applicant_check = await self.independent(
                row,
                self.staff,
                {"claim": "claim", "transfer": "handover"}.get(
                    body.action, "disposition"
                ),
            )
            recipient = None
            reason = None
            if isinstance(body, dto.Transfer):
                if body.target in (self.who, row.owner_actor_id, reviewer):
                    raise ForbiddenError(code="invalid_recipient")
                target = await peer(body.target)
                if reviewer_id(target) != body.target or target.roles != (REVIEWER,):
                    raise ForbiddenError(code="target_unavailable")
                recipient = await self.independent(row, target, "receive")
                if await peer(body.target) != target:
                    raise ForbiddenError(code="target_unavailable")
                reviewer = body.target
            elif isinstance(body, dto.Claim):
                if row.state == "pending":
                    state = "reviewing"
                reviewer = self.who
            elif isinstance(body, dto.Decline):
                state = "unavailable"
                reason = body.public_reason
            elif isinstance(body, dto.Prepare):
                required = ProgramEnvironment.model_validate(row.environment)
                if required.is_baseline():
                    raise AppException("environment_already_supported", 409)
                job, passed = await self.repo.prepare(required.canonical_requirements())
                state = "verification" if passed else "preparing"
            elif isinstance(body, dto.Verify):
                if row.check_id != body.check_id:
                    raise AppException("request_changed", 409)
                state = "ready"
            else:
                raise ForbiddenError()
            # Re-read both the selected job and live assignment after any waits.
            if await current() != self.staff or reviewer_id(self.staff) != self.who:
                raise ForbiddenError(code="assignment_changed")
            record = await self.repo.record(
                row,
                who=self.who,
                role=self.role,
                body=body,
                proof=proof,
                reviewer=reviewer,
                state=state,
                reason=reason,
                job=job,
                check=applicant_check,
                recipient=recipient,
            )
            if not record:
                raise AppException("request_changed", 409)
            return dto.Receipt.model_validate(record)
