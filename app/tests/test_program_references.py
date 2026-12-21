from uuid import uuid4

import httpx
import pytest

from app.application.errors.exceptions import BadGatewayError, ServiceUnavailableError
from app.domain.workbench.program_controls import ProgramTarget
from app.infrastructure.external.program_references import draft_references


async def test_program_link_response_must_belong_to_actor_and_version():
    target = ProgramTarget(source_id=uuid4(), version=3, digest="sha256:" + "f" * 64)
    url = "https://lab.test/api/internal/v1/knowlab"
    item = {"method_id": str(uuid4()), "title": "核对履约", "revision": 3}
    result = target.model_dump(mode="json") | dict(
        owner_digest="a" * 64,
        items=[item],
        after=None,
        inventory={"total": 1, "fingerprint": "f" * 64},
    )
    status = 200

    def handler(request):
        assert request.method == "GET" and request.url.path.endswith(
            f"/programs/{target.source_id}/3/drafts"
        )
        assert request.headers["Authorization"] == "Bearer user"
        assert request.headers["X-Owner-Digest"] == "a" * 64
        assert not request.content
        return httpx.Response(status, json=reply)

    async def get(after=None):
        return await draft_references(
            url, "user", "a" * 64, target, after, transport=httpx.MockTransport(handler)
        )

    reply = result
    page = await get()
    assert page.items[0].title == "核对履约" and "owner_digest" not in page.model_dump()
    with pytest.raises(BadGatewayError):
        await get(page.items[0].method_id)
    for wrong in (
        {"owner_digest": "b" * 64},
        {"source_id": str(uuid4())},
        {"version": 2},
        {"digest": "sha256:" + "a" * 64},
        {"inventory": {"total": 14, "fingerprint": "f" * 64}},
        {"inventory": {"total": 0, "fingerprint": "f" * 64}},
        {"items": [item, item]},
        {"items": [item | {"source": "private"}]},
        {"after": item["method_id"]},
    ):
        reply = result | wrong
        with pytest.raises(BadGatewayError):
            await get()
    for code in (403, 404, 503):
        status = code
        with pytest.raises(ServiceUnavailableError):
            await get()
