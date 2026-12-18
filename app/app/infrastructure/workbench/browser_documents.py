"""Outbound document reader. The sandbox never supplies a destination or HTTP fields."""

import asyncio
from email.message import Message
from ipaddress import ip_address

import httpx

from app.domain.workbench.browser_operations import ReadForm
from app.domain.workbench.capabilities import CapabilityError, CapabilityOutcomeUnknown
from app.infrastructure.workbench.capability_mcp import public_address


class Documents:
    def __init__(self, form: ReadForm, key: str):
        self.entry = form.entry
        self.result = form.target(key)
        self.pin = None
        self.next = 1

    async def read(self, step: int, authorize):
        if step not in (1, 3) or step != self.next:
            raise CapabilityError("Document already requested or out of sequence")
        self.next = 3 if step == 1 else 0
        address = await public_address(self.entry)
        ip, host = address
        identity = ip_address(ip)
        if (
            not identity.is_global
            or identity.is_multicast
            or identity.is_reserved
            or (self.pin and address != self.pin)
        ):
            raise CapabilityError("Site address changed or is not public")
        self.pin = address
        url = self.entry if step == 1 else self.result
        target = httpx.URL(url).copy_with(host=ip)
        request = httpx.Request(
            "GET",
            target,
            headers={
                "Host": host,
                "Accept": "text/html",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-store",
            },
            extensions={
                "sni_hostname": host,
                "timeout": httpx.Timeout(6, connect=3).as_dict(),
            },
        )
        # The low-level transport has neither a cookie jar nor URL access logging.
        async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport:
            await authorize()
            try:
                async with asyncio.timeout(9):
                    response = await transport.handle_async_request(request)
                    try:
                        return await html(response)
                    finally:
                        await response.aclose()
            except (OSError, TimeoutError, httpx.HTTPError):
                raise CapabilityOutcomeUnknown("Site response not confirmed") from None


async def html(response):
    headers = response.headers
    mime = Message()
    mime["Content-Type"] = headers.get("content-type", "")
    if (
        response.status_code != 200
        or mime.get_content_type() != "text/html"
        or mime.get_content_charset("utf-8") not in ("utf-8", "utf8")
        or headers.get("content-encoding", "identity").lower() != "identity"
        or any(key in headers for key in ("location", "refresh", "content-disposition"))
    ):
        raise CapabilityError("Expected one HTML page without redirects or files")
    content = bytearray()
    async for piece in response.aiter_raw():
        if len(content) + len(piece) > 524288:
            raise CapabilityError("Page exceeds the approved size")
        content.extend(piece)
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        raise CapabilityError("Invalid page encoding") from None
