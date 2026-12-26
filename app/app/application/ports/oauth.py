"""Transport and locked setup state for the original authorization."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

from app.domain.workbench.connection_oauth import OAuthProvider
from app.domain.workbench.mcp_services import McpService

type PageRecorder = Callable[[int, list[dict[str, Any]], str | None], Awaitable[None]]
type BeforeSend = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class SetupRef:
    operation_id: UUID
    handoff_id: UUID | None


@dataclass(frozen=True, slots=True)
class Authorization(SetupRef):
    connection_name: str
    service_id: str
    service_revision: int
    target_id: str | None
    target_revision: int | None
    expected_subject: str | None
    connection_id: UUID | None
    revision: int | None
    discovery_id: UUID | None
    request_digest: str
    status: str
    provider_id: str
    locale: str
    binding: str
    redirect_uri: str
    expired: bool
    verifier: str | None = field(repr=False)
    requested: list[str] | None
    callback_digest: str | None


class AccountTransport(Protocol):
    async def token(
        self, provider: OAuthProvider, grant: dict[str, Any]
    ) -> dict[str, Any]: ...
    async def account(
        self, provider: OAuthProvider | McpService, access: str
    ) -> dict[str, Any]: ...
    async def revoke(self, provider: OAuthProvider, token: str, hint: str) -> bool: ...
