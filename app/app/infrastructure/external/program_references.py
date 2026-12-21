"""Read current KnowLab draft references under the maintainer's own login."""

import asyncio
from urllib.parse import urlsplit

import httpx

from app.application.errors.exceptions import BadGatewayError, ServiceUnavailableError
from app.domain.workbench.formal_method_admission_generated import ProgramDraftLinks
from app.domain.workbench.program_references import DraftReport


async def draft_references(base, token, owner_digest, target, after, *, transport=None):
    base = base.rstrip("/")
    url = urlsplit(base)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or url.path != "/api/internal/v1/knowlab"
    ):
        raise ServiceUnavailableError(code="workshop_unconfigured")
    params = {"digest": target.digest}
    if after:
        params["after"] = str(after)
    try:
        async with (
            asyncio.timeout(8),
            httpx.AsyncClient(
                timeout=6, transport=transport, follow_redirects=False
            ) as client,
        ):
            response = await client.get(
                f"{base}/programs/{target.source_id}/{target.version}/drafts",
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Owner-Digest": owner_digest,
                },
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        raise ServiceUnavailableError(code="workshop_unavailable") from exc
    if response.status_code != 200:
        raise ServiceUnavailableError(code="workshop_unavailable")
    try:
        page = ProgramDraftLinks.model_validate_json(response.content)
        if (
            page.owner_digest != owner_digest
            or page.source_id != target.source_id
            or page.version != target.version
            or page.digest != target.digest
            or (after and any(item.method_id <= after for item in page.items))
        ):
            raise ValueError("Unrelated draft page")
    except ValueError as exc:
        raise BadGatewayError(code="workshop_invalid") from exc
    if after is None and (
        len(page.items) != min(page.inventory.total, 12)
        or (page.after is not None) != (page.inventory.total > 12)
    ):
        raise BadGatewayError(code="workshop_invalid")
    return DraftReport(
        **target.model_dump(),
        items=page.items,
        after=page.after,
        inventory=page.inventory,
    )
