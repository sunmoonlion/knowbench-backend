"""A connection may negotiate a session, but receives no tool request until dispatch."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol

from app.application.ports.oauth import PageRecorder

type McpSend = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class McpPort(Protocol):
    async def discover(
        self, url: str, token: str | None, *, record_page: PageRecorder | None = None
    ) -> list[dict[str, Any]]: ...

    def open_call(
        self, url: str, token: str | None
    ) -> AbstractAsyncContextManager[McpSend]: ...
