"""Bounded Streamable HTTP MCP adapter with pinned public DNS and no redirects."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx

from app.domain.workbench.capabilities import (
    CapabilityAuthOutcomeUnknown,
    CapabilityError,
    CapabilityOutcomeUnknown,
    CapabilityReauthRequired,
)
from app.domain.workbench.tool_registry import ToolRegistration

MAX_BYTES = 1024 * 1024
MAX_PAGES = 10
MAX_TOOLS = 100
MAX_CURSOR = 4096


async def public_address(url: str) -> tuple[str, str]:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise CapabilityError("Invalid MCP endpoint") from exc
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or port not in (None, 443)
    ):
        raise CapabilityError(
            "Only reviewed HTTPS endpoints on port 443 without credentials or query strings are supported"
        )
    try:
        addresses = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                parts.hostname, 443, type=socket.SOCK_STREAM
            ),
            5,
        )
    except (TimeoutError, OSError) as exc:
        raise CapabilityError("MCP endpoint DNS is unavailable") from exc
    ips = [str(a[4][0]) for a in addresses]
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise CapabilityError(
            "MCP endpoint must resolve exclusively to public addresses"
        )
    # The URL used for the socket is this exact IP; Host and TLS SNI keep the original identity.
    return ips[0], parts.hostname


class RemoteMcp:
    def __init__(self, allowed_urls: tuple[str, ...] = ()):
        self._approved_urls = allowed_urls

    @asynccontextmanager
    async def connect(self, url, token):
        if url not in self._approved_urls:
            raise CapabilityError(
                "This MCP endpoint is not in the reviewed service directory"
            )
        ip, host = await public_address(url)
        target = httpx.URL(url).copy_with(host=ip)
        headers = {
            "Host": host,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if token:
            headers["Authorization"] = "Bearer " + token
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=5),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            sequence = 0

            async def rpc(method, params=None, *, notification=False):
                nonlocal sequence
                sequence += 1
                body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
                if not notification:
                    body["id"] = sequence
                try:
                    async with client.stream(
                        "POST",
                        target,
                        headers=headers,
                        json=body,
                        extensions={"sni_hostname": host},
                    ) as response:
                        if (
                            response.status_code in (401, 403)
                            and method != "tools/call"
                        ):
                            raise CapabilityReauthRequired(
                                "MCP authentication requires renewal"
                            )
                        if response.status_code == 401 and method == "tools/call":
                            raise CapabilityAuthOutcomeUnknown(
                                "External authorization expired; check the operation outcome before retrying."
                            )
                        if response.status_code not in (200, 202, 204):
                            raise CapabilityError("MCP service rejected the request")
                        session_id = response.headers.get("mcp-session-id")
                        if session_id and len(session_id) <= 256:
                            headers["Mcp-Session-Id"] = session_id
                        if notification:
                            return {}
                        data = bytearray()
                        reply = None
                        sse = "text/event-stream" in response.headers.get(
                            "content-type", ""
                        )
                        async for chunk in response.aiter_bytes():
                            data.extend(chunk)
                            if len(data) > MAX_BYTES:
                                raise CapabilityError(
                                    "MCP response exceeds the size limit"
                                )
                            if sse:
                                # Return at the matching complete event, not at stream EOF.
                                events = (
                                    bytes(data)
                                    .replace(b"\r\n", b"\n")
                                    .split(b"\n\n")[:-1]
                                )
                                for event in events:
                                    value = b"\n".join(
                                        line[5:].lstrip()
                                        for line in event.splitlines()
                                        if line.startswith(b"data:")
                                    )
                                    if value:
                                        candidate = json.loads(value)
                                        if (
                                            isinstance(candidate, dict)
                                            and candidate.get("id") == sequence
                                        ):
                                            reply = candidate
                                            break
                                if reply is not None:
                                    break
                        if not sse:
                            reply = json.loads(data)
                        if not isinstance(reply, dict) or reply.get("id") != sequence:
                            raise CapabilityError("MCP returned an invalid response")
                        if "error" in reply:
                            error = reply["error"]
                            if (
                                "result" in reply
                                or not isinstance(error, dict)
                                or type(error.get("code")) is not int
                                or not isinstance(error.get("message"), str)
                            ):
                                raise CapabilityError("MCP returned an invalid error")
                            # A correlated protocol response is an explicit result,
                            # unlike a proxy HTTP error or an incomplete response.
                            return {"isError": True, "content": [], "error": error}
                        if not isinstance(reply.get("result"), dict):
                            raise CapabilityError("MCP returned an invalid result")
                        return reply["result"]
                except (
                    httpx.ConnectError,
                    httpx.ConnectTimeout,
                    httpx.PoolTimeout,
                ) as exc:
                    # No HTTP request was sent on this connection.
                    raise CapabilityError(
                        "MCP connection unavailable before dispatch"
                    ) from exc
                except CapabilityAuthOutcomeUnknown:
                    raise
                except CapabilityError as exc:
                    if method == "tools/call":
                        raise CapabilityOutcomeUnknown(
                            "External outcome is unknown. Check the provider before retrying."
                        ) from exc
                    raise
                except (
                    httpx.HTTPError,
                    ValueError,
                    UnicodeError,
                    RecursionError,
                ) as exc:
                    error_type = (
                        CapabilityOutcomeUnknown
                        if method == "tools/call"
                        else CapabilityError
                    )
                    raise error_type(
                        "MCP response unavailable; a submitted operation may have an unknown outcome"
                    ) from exc

            hello = await rpc(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "sunmoon-capabilities", "version": "1"},
                },
            )
            version = hello.get("protocolVersion")
            if version not in ("2025-06-18", "2025-03-26"):
                raise CapabilityError("Unsupported MCP protocol version")
            headers["MCP-Protocol-Version"] = version
            await rpc("notifications/initialized", notification=True)
            yield rpc

    async def discover(self, url, token, *, record_page=None):
        """A cursor belongs to one authenticated listing. Never merge attempts."""
        tools, cursor = [], None
        names: set[str] = set()
        cursors: set[str] = set()
        try:
            async with asyncio.timeout(45), self.connect(url, token) as rpc:
                for number in range(1, MAX_PAGES + 1):
                    page = await rpc("tools/list", {"cursor": cursor} if cursor else {})
                    if not isinstance(page.get("tools"), list):
                        raise CapabilityError("MCP tool list is missing")
                    batch = []
                    for item in page["tools"]:
                        if len(names) >= MAX_TOOLS:
                            raise CapabilityError("MCP has more than 100 tools")
                        registered = ToolRegistration.discover("mcp", url, item)
                        if registered.name in names:
                            raise CapabilityError("Duplicate MCP tool name")
                        names.add(registered.name)
                        batch.append(registered.descriptor())
                    cursor = page.get("nextCursor")
                    if record_page:
                        await record_page(
                            number,
                            batch,
                            cursor
                            if isinstance(cursor, str) and len(cursor) <= MAX_CURSOR
                            else None,
                        )
                    if "nextCursor" in page:
                        if (
                            not isinstance(cursor, str)
                            or not cursor.strip()
                            or len(cursor) > MAX_CURSOR
                            or cursor in cursors
                        ):
                            raise CapabilityError(
                                "Invalid or repeated MCP pagination cursor"
                            )
                        cursors.add(cursor)
                    tools.extend(batch)
                    if cursor is None:
                        return tools
            raise CapabilityError("MCP pagination exceeds the limit")
        except TimeoutError as exc:
            raise CapabilityError("MCP discovery timed out") from exc

    async def call(self, url, token, name, arguments):
        return await self.call_checked(url, token, name, arguments, before_send=None)

    async def call_checked(self, url, token, name, arguments, *, before_send):
        # Never retry tools/call: transport failure after dispatch is an unknown outcome.
        dispatching = False
        try:
            async with asyncio.timeout(45), self.connect(url, token) as rpc:
                if before_send is not None:
                    await before_send()
                dispatching = True
                return await rpc("tools/call", {"name": name, "arguments": arguments})
        except TimeoutError as exc:
            error_type = CapabilityOutcomeUnknown if dispatching else CapabilityError
            raise error_type("MCP operation timed out") from exc
