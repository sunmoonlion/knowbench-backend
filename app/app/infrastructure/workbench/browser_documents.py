"""Outbound document reader. The sandbox never supplies a destination or HTTP fields."""

import asyncio
from email.message import Message
from ipaddress import ip_address
from typing import overload
from urllib.parse import urlsplit

import httpx

from app.application.ports.oauth import BeforeSend
from app.domain.workbench.browser_operations import FileListing, ReadForm
from app.domain.workbench.capabilities import CapabilityError, CapabilityOutcomeUnknown
from app.domain.workbench.formal_method_generated import FileManifestFields
from app.domain.workbench.program_inbox import check_content
from app.infrastructure.workbench.capability_mcp import public_address


class Documents:
    def __init__(self, form: ReadForm, key: str):
        self.entry = form.entry
        self.format = form.format
        self.result = form.target(key)
        self.pin = None
        self.next = 1

    async def read(self, step: int, authorize: BeforeSend) -> str:
        if step not in (1, 3) or step != self.next:
            raise CapabilityError("Document already requested or out of sequence")
        self.next = 3 if step == 1 else 0
        return await self._get(self.entry if step == 1 else self.result, authorize)

    async def original(self, listing: FileListing, authorize: BeforeSend) -> bytes:
        # A separate approved action. Derive both route and query from the
        # reviewed form, never from an href or a client-provided filename.
        if self.next != 1 or not isinstance(self.format, FileManifestFields):
            raise CapabilityError("File operation not approved")
        self.next = 0
        target = urlsplit(self.result)._replace(path=self.format.path).geturl()
        return await self._get(target, authorize, listing)

    @overload
    async def _get(
        self, url: str, authorize: BeforeSend, listing: None = None
    ) -> str: ...

    @overload
    async def _get(
        self, url: str, authorize: BeforeSend, listing: FileListing
    ) -> bytes: ...

    async def _get(
        self, url: str, authorize: BeforeSend, listing: FileListing | None = None
    ) -> str | bytes:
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
        target = httpx.URL(url).copy_with(host=ip)
        request = httpx.Request(
            "GET",
            target,
            headers={
                "Host": host,
                "Accept": "*/*" if listing else "text/html",
                **({"If-Match": f'"{listing.version}"'} if listing else {}),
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
                        if listing:
                            return await attachment(response, listing)
                        return await html(response)
                    finally:
                        await response.aclose()
            except (OSError, TimeoutError, httpx.HTTPError):
                raise CapabilityOutcomeUnknown("Site response not confirmed") from None


async def attachment(response, listing: FileListing) -> bytes:
    headers = response.headers
    if (
        response.status_code != 200
        or headers.get("etag") != f'"{listing.version}"'
        or headers.get("content-length") != str(listing.bytes)
        or headers.get("content-disposition")
        not in {
            f'attachment; filename="{listing.name}"',
            f"attachment; filename={listing.name}",
        }
        or headers.get("content-encoding", "identity").lower() != "identity"
        or any(
            key in headers
            for key in ("content-range", "transfer-encoding", "location", "refresh")
        )
    ):
        raise CapabilityError("Source did not return the approved attachment")
    content = bytearray()
    async for piece in response.aiter_raw():
        if len(content) + len(piece) > listing.bytes:
            raise CapabilityError("Attachment exceeds the approved size")
        content.extend(piece)
    raw = bytes(content)
    check_content(listing, raw)
    return raw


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
