"""Owner-bound credential, setup, discovery and publication records."""

from collections.abc import Sequence
from typing import Any, Protocol
from uuid import UUID

from app.application.ports.oauth import Authorization, SetupRef
from app.domain.workbench.connection_changes import ConnectionPreview, ConnectionReceipt
from app.domain.workbench.connection_credentials import Credential
from app.domain.workbench.connection_oauth import OAuthProvider, OAuthStart
from app.domain.workbench.connection_setup import ConnectionResult, ConnectionResults
from app.domain.workbench.mcp_refresh import RefreshPage, RefreshReceipt
from app.domain.workbench.mcp_services import McpService

type Record = dict[str, Any]


class ConnectionStore(Protocol):
    async def setup_results(
        self, owner: str, before: UUID | None
    ) -> ConnectionResults: ...
    async def refresh_page(
        self, owner: str, connection: UUID, before: UUID | None
    ) -> RefreshPage: ...
    async def receive_refresh(
        self, owner: str, connection: UUID, discovery: UUID
    ) -> None: ...
    async def account_credential(
        self, owner: str, asset: Record, *, maintenance: bool = False
    ) -> tuple[Credential, int]: ...
    async def credential_matches(
        self, owner: str, asset: Record, generation: int
    ) -> bool: ...
    async def rotate_account_credential(
        self, owner: str, asset: Record, version: int, sealed: Credential
    ) -> int: ...
    async def setup_result(self, owner: str, operation: UUID) -> ConnectionResult: ...
    async def prior_setup(
        self, owner: str, operation: UUID, *, claim: str | None
    ) -> ConnectionResult | None: ...
    async def begin_setup(
        self,
        owner: str,
        op: UUID,
        request: str,
        spec: McpService,
        auth: str,
        handoff: UUID | None,
        asset: Record | None,
        name: str,
    ) -> None: ...
    async def move_setup(
        self,
        owner: str,
        operation: UUID,
        status: str,
        *,
        saved: Record | None = None,
        discovery: UUID | None = None,
        previous: str | None = None,
    ) -> None: ...
    async def publish_setup_tools(
        self, owner: str, asset: Record, detail: Record
    ) -> None: ...
    async def register_authorization(
        self,
        owner: str,
        body: OAuthStart,
        provider: OAuthProvider,
        state: str,
        verifier: str,
        redirect: str,
    ) -> None: ...
    async def overdue_authorizations(self, owner: str) -> list[SetupRef]: ...
    async def locked_authorization(
        self,
        owner: str,
        *,
        state: str | None = None,
        provider: str | None = None,
        operation: UUID | None = None,
    ) -> Authorization: ...
    async def consume_verifier(
        self, owner: str, operation: UUID, fingerprint: str | None
    ) -> None: ...
    async def record_grant(
        self, owner: str, op: UUID, scopes: Sequence[str]
    ) -> None: ...
    async def record_revocation(self, owner: str, op: UUID, status: str) -> None: ...
    async def current_connection_calls(
        self, owner: str, asset_id: str
    ) -> list[Record]: ...
    async def mcp_connection_receipt(
        self,
        owner: str,
        asset_id: str,
        operation: UUID | None = None,
        *,
        claim: str | None = None,
    ) -> ConnectionReceipt | None: ...
    async def record_connection_change(
        self,
        owner: str,
        preview: ConnectionPreview,
        operation: UUID,
        proof: str,
        status: str,
        *,
        publication: int | None = None,
        external: str = "none",
        discovery: UUID | None = None,
    ) -> None: ...
    async def finish_connection_resume(
        self, discovery: UUID, status: str, publication: int | None
    ) -> None: ...
    async def confirm_connection_revocation(
        self, owner: str, operation: UUID, revision: int
    ) -> None: ...
    async def connected_sessions(
        self, owner: str, asset_id: str, keys: dict[str, str]
    ) -> list[Record]: ...
    async def refresh_receipt(
        self, owner: str, connection: str, operation: UUID, *, claim: int | None = None
    ) -> RefreshReceipt | None: ...
    async def open_refresh(
        self, owner: str, asset: Record, spec: McpService, operation: UUID | None
    ) -> UUID | None: ...
    async def record_refresh_page(
        self,
        spec: McpService,
        attempt: UUID,
        number: int,
        batch: list[Record],
        cursor: str | None,
        held: list[str],
    ) -> None: ...
    async def close_refresh(
        self,
        attempt: UUID,
        status: str,
        *,
        publication: int | None = None,
        tools: list[Record] | None = None,
        changes: list[Record] | None = None,
        held: list[str] | None = None,
        continuity: Record | None = None,
    ) -> bool: ...
