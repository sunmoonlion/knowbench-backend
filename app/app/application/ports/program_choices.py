"""Persistence required for choosing programs. No grant or dispatch operations."""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol
from uuid import UUID

from app.domain.classification import Query
from app.domain.workbench.capabilities import DiscoverySettings
from app.domain.workbench.conversation_programs import (
    ConversationVersion,
    ProgramDefaultReceipt,
    ProgramDefaults,
    ProgramSummary,
    SaveProgramDefaults,
)
from app.domain.workbench.method_capabilities import ProgramPin
from app.domain.workbench.program_catalog import CatalogEntry
from app.domain.workbench.program_controls import ProgramControlRecord, ProgramTarget
from app.domain.workbench.program_references import StoredReference
from app.domain.workbench.resource_catalog import ResourceQuery


class ProgramChoices(Protocol):
    def transaction(
        self, *, independent: bool = False
    ) -> AbstractAsyncContextManager[None]: ...

    async def search_programs(
        self, owner: str, query: ResourceQuery, plan: Query | None
    ) -> Sequence[ProgramSummary]: ...

    async def chosen_programs(
        self, owner: str, pins: Sequence[ConversationVersion], *, lock: bool = False
    ) -> Sequence[CatalogEntry]: ...

    async def program_defaults(self, owner: str) -> ProgramDefaultReceipt | None: ...

    async def default_program_receipt(
        self, owner: str, operation: UUID, *, for_change: bool = False
    ) -> ProgramDefaultReceipt | None: ...

    async def record_program_defaults(
        self, owner: str, command: SaveProgramDefaults, choices: ProgramDefaults
    ) -> ProgramDefaultReceipt: ...

    async def program_control(
        self, owner: str, target: ProgramTarget, *, lock: bool = False
    ) -> ProgramControlRecord: ...

    async def discovery_settings(self, owner: str) -> DiscoverySettings: ...

    async def program_references(
        self, owner: str, target: ProgramPin
    ) -> Sequence[StoredReference]: ...
