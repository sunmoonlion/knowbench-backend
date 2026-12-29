from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from app.domain.workbench.mcp_reviews import Evidence, Filing, ReviewRequest
from app.infrastructure.workbench import mcp_decisions, mcp_deployments, mcp_rules


def dossier(spec, operations, *, agent=True, direct=False):
    return Filing(
        service_id=spec.service_id,
        config_digest=spec.fingerprint,
        rules=tuple(
            Evidence(
                policy=p,
                report="isolated-dry-run",
                report_digest="1" * 64,
                recovery="get-by-request",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                agent=agent,
                direct=direct,
            )
            for p in operations
        ),
    )


async def file(factory, spec, batch):
    async with factory.begin() as session:
        assert await mcp_rules.file_rules(session, spec, batch)


async def review(factory, staff, settings, *, agent=True, direct=False):
    [spec] = settings.workbench_mcp_services
    async with factory() as session:
        page = await mcp_deployments.reviewed_operations(
            session, staff, settings, spec.service_id, revision=spec.revision
        )
    body = ReviewRequest(
        action="review_modes",
        operation_id=uuid4(),
        revision=spec.revision,
        basis=page["listing"]["digest"],
        items=tuple(
            dict(
                rule_digest=r.rule_digest,
                previous=r.previous,
                agent=agent,
                direct=direct,
            )
            for item in page["items"]
            if (r := item["proposal"])
        ),
    )
    async with factory() as session:
        receipt = await mcp_decisions.decide(
            session,
            staff,
            settings,
            spec.service_id,
            body,
            check_staff=AsyncMock(return_value=staff),
        )
    return body, receipt
