from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.domain.classification import Query
from app.domain.workbench.capabilities import DiscoverySettings, DiscoveryUpdate
from app.domain.workbench.resource_catalog import (
    LicensedEntry,
    Resource,
    ResourceEdit,
    ResourceRows,
    ResourceSearch,
    ResourceTarget,
    SpecialtyReceipt,
)
from app.domain.workbench.resource_history import UsageFilters, VisibilityChoice
from app.domain.workbench.tool_operations import OperationCatalog


class ResourceCenterStore(Protocol):
    async def set_usage_visibility(
        self, owner: str, record_id: UUID, body: VisibilityChoice
    ) -> dict[str, Any]: ...
    async def update_discovery(
        self, owner: str, body: DiscoveryUpdate
    ) -> DiscoverySettings: ...
    async def program_versions(
        self, owner: str, source_id: UUID, revision: int
    ) -> list[dict[str, Any]]: ...
    async def resource_page(
        self,
        owner: str,
        query: ResourceSearch,
        operations: OperationCatalog,
        releases: dict[str, int],
        extra: list[tuple[Resource, list[LicensedEntry]]],
        plan: Query | None,
        target: ResourceTarget | None,
        *,
        detail: bool,
    ) -> ResourceRows: ...
    async def resource_specialty_receipt(
        self, owner: str, operation: UUID, proof: str | None = None
    ) -> SpecialtyReceipt | None: ...
    async def save_resource_specialty(
        self,
        owner: str,
        body: ResourceEdit,
        proof: str,
        groups: dict[str, list[str]],
        paths: list[str],
    ) -> SpecialtyReceipt: ...
    async def grant_registrations(self, owner: str) -> Sequence[Mapping[str, Any]]: ...
    async def grant_tasks(self, owner: str, task_id: UUID | None) -> Sequence[UUID]: ...
    async def grant_reads(
        self, owner: str, task_id: UUID | None
    ) -> Sequence[Mapping[str, Any]]: ...
    async def session_method_grants(
        self, owner: str
    ) -> Sequence[Mapping[str, Any]]: ...
    async def history_clock(self) -> datetime: ...
    async def usage_rows(
        self,
        owner: str,
        filters: UsageFilters,
        as_of: datetime,
        after: tuple[datetime, UUID] | None,
    ) -> list[dict[str, Any]]: ...
    async def usage_evidence(self, owner: str, record_id: UUID) -> dict[str, Any]: ...
    async def resource_meters(
        self, owner: str, row: dict[str, Any]
    ) -> list[dict[str, Any]]: ...
    async def handoff_context(self, owner: str, sid: str) -> dict[str, Any]: ...
    async def handoff_operation(
        self, owner: str, operation: UUID
    ) -> Mapping[str, Any] | None: ...
    async def insert_handoff(self, values: dict[str, Any]) -> Mapping[str, Any]: ...
    async def resource_handoff(
        self, owner: str, reference: UUID, *, lock: bool = False
    ) -> Mapping[str, Any]: ...
    async def advance_handoff(
        self,
        owner: str,
        reference: UUID | None,
        expected: str,
        status: str,
        asset: dict[str, Any] | None = None,
    ) -> None: ...
