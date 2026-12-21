"""One site, one authorized request, one exact file matching the source listing."""

from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from test_browser_operations_db import LISTING, MANIFEST

from app.domain.workbench.browser_operations import FileListing
from app.domain.workbench.capabilities import CapabilityError, CapabilityOutcomeUnknown
from app.infrastructure.workbench import browser_documents as docs

ORIGINAL = (Path(__file__).parent / "examples/fulfillment/shipments.csv").read_bytes()
FILE = FileListing.model_validate(LISTING)


@pytest.mark.parametrize(
    "case",
    [
        "verified",
        "truncated",
        "substituted",
        "overflow",
        "not_public",
        "lost",
        "denied",
        "redirect",
        "range",
        "version",
        "encoding",
        "name",
        "length",
        "ambiguous",
    ],
)
async def test_claim_can_only_fetch_one_exact_original(monkeypatch, case):
    address = "127.0.0.1" if case == "not_public" else "8.8.8.8"
    monkeypatch.setattr(
        docs, "public_address", AsyncMock(return_value=(address, "tools.example.test"))
    )
    authorized = AsyncMock(
        side_effect=CapabilityError("withdrawn") if case == "denied" else None
    )
    requests = []

    async def send(self, request):
        authorized.assert_awaited_once()
        requests.append(request)
        assert str(request.url) == "https://8.8.8.8/export?item=DEMO-12"
        assert request.method == "GET"
        assert request.headers["if-match"] == '"r13"'
        assert (
            request.headers["host"]
            == request.extensions["sni_hostname"]
            == "tools.example.test"
        )
        assert not {"authorization", "cookie"} & set(request.headers)
        if case == "lost":
            raise httpx.ReadTimeout("missing")
        headers = httpx.Headers(
            {
                "etag": '"r13"',
                "content-length": "544",
                "content-disposition": 'attachment; filename="shipments.csv"',
            }
        )
        headers.update(
            {
                "redirect": {"location": "https://elsewhere.example/export"},
                "range": {"content-range": "bytes 0-543/1024"},
                "version": {"etag": 'W/"r13"'},
                "encoding": {"content-encoding": "gzip"},
                "name": {
                    "content-disposition": 'attachment; filename="../shipments.csv"'
                },
                "length": {"content-length": "1024"},
                "ambiguous": {
                    "content-disposition": 'attachment; filename="shipments.csv"; filename*=other'
                },
            }.get(case, {})
        )
        data = {
            "overflow": ORIGINAL + b"x",
            "truncated": ORIGINAL[:-1],
            "substituted": ORIGINAL[:-1] + b"x",
        }.get(case, ORIGINAL)
        return httpx.Response(
            302 if case == "redirect" else 200,
            headers=headers,
            stream=httpx.ByteStream(data),
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    reader = docs.Documents(MANIFEST.form, "DEMO-12")
    if case == "verified":
        assert await reader.original(FILE, authorized) == ORIGINAL
    else:
        with pytest.raises(
            CapabilityOutcomeUnknown if case == "lost" else CapabilityError
        ):
            await reader.original(FILE, authorized)
    with pytest.raises(CapabilityError):
        await reader.original(FILE, authorized)
    assert len(requests) == (0 if case in ("not_public", "denied") else 1)
    assert authorized.await_count == (0 if case == "not_public" else 1)
