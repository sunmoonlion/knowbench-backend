"""KnowBench only needs an independently checked result for one operation."""

from datetime import UTC, datetime
from functools import lru_cache

from pydantic import ValidationError

from app.application.dto.relationship import AccountRef, ConflictCheck, ConflictReceipt
from app.application.errors.exceptions import (
    BadGatewayError,
    ForbiddenError,
    ServiceUnavailableError,
)
from app.infrastructure.external.service_client import ServiceClient, service_relation


@lru_cache(maxsize=1)
def _client() -> ServiceClient:
    relation = service_relation("knowservice", "runtime-conflict")
    if not relation:
        raise ServiceUnavailableError(code="runtime_check_unconfigured")
    return ServiceClient(relation, timeout=5)


async def verify_relationship(check: ConflictCheck) -> ConflictReceipt:
    try:
        status, body = await _client().request(
            "POST",
            "/api/internal/v1/accounts/runtime-conflict",
            json=check.model_dump(mode="json"),
        )
        receipt = ConflictReceipt.model_validate(body)
    except (ValidationError, BadGatewayError, ServiceUnavailableError):
        raise ServiceUnavailableError(code="conflict_unavailable") from None
    age = (datetime.now(UTC) - receipt.checked_at).total_seconds()
    if (
        status != 200
        or not receipt.covers(check.source, check.issue)
        or not -5 <= age <= 30
        or (receipt.result != "unknown" and receipt.revision == 0)
    ):
        raise ServiceUnavailableError(code="conflict_unavailable")
    return receipt


async def staff_conflict(row, staff, step):
    check = ConflictCheck(
        source="knowbench",
        issue=row.id,
        revision=row.revision,
        action=step,
        candidate=AccountRef(
            issuer=staff.issuer, organization="sunmoon-staff", subject=staff.subject
        ),
        reporter=AccountRef(
            issuer=row.issuer, organization=row.organization, subject=row.subject
        ),
    )
    return await verify_relationship(check)


async def independent(row, staff, step):
    proof = await staff_conflict(row, staff, step)
    if proof.result != "different":
        raise ForbiddenError(code="independent_review_required")
    return proof.check_id
