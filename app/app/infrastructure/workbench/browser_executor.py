"""Exactly one authenticated provisioner stream per isolated browser."""

import json
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import UUID

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.domain.workbench.capabilities import CapabilityError


class DirectConnection(connect):
    def process_redirect(self, exc):
        # A service credential is valid only at the configured provisioner.
        return exc


class Stream:
    def __init__(self, socket):
        self.socket = socket

    async def send(self, frame: dict):
        try:
            await self.socket.send(
                json.dumps(
                    frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                )
            )
        except WebSocketException:
            raise OSError("Browser receiver closed") from None

    async def receive(self):
        try:
            data = await self.socket.recv()
        except WebSocketException:
            raise EOFError("Browser response interrupted") from None
        if not isinstance(data, str):
            raise OSError("Invalid browser reply")
        return data


class BrowserExecutor:
    @staticmethod
    def documents(form, key):
        from app.infrastructure.workbench.browser_documents import Documents

        return Documents(form, key)

    def __init__(self, url, token):
        parts = urlsplit(url)
        scheme = {"https": "wss", "http": "ws"}.get(parts.scheme)
        if (
            not scheme
            or parts.username is not None
            or parts.query
            or parts.fragment
            or not parts.hostname
        ):
            raise ValueError("Invalid provisioner address")
        self.url = parts._replace(scheme=scheme).geturl().rstrip("/")
        self.token = token

    @asynccontextmanager
    async def connect(self, owner, run):
        path = f"{self.url}/v1/browser-executions/{UUID(str(owner))}/{UUID(str(run))}"
        try:
            async with DirectConnection(
                path,
                proxy=None,
                additional_headers={"Authorization": f"Bearer {self.token}"},
                open_timeout=42,
                close_timeout=3,
                max_size=16384,
                compression=None,
            ) as socket:
                yield Stream(socket)
        except (TimeoutError, OSError, WebSocketException):
            raise CapabilityError("Browser provisioner is unavailable") from None


def configured_browser(settings):
    if settings.workbench_provisioner_url and settings.workbench_provisioner_token:
        return BrowserExecutor(
            settings.workbench_provisioner_url, settings.workbench_provisioner_token
        )
    return None
