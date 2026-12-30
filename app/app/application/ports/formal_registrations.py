"""Stored validations, immutable method pins and an owner's selected installation."""

from typing import Any, Protocol
from uuid import UUID

from app.domain.workbench.formal_method_generated import MethodRef


class FormalRegistrations(Protocol):
    async def incubation_asset(
        self, owner: str, reference: MethodRef
    ) -> UUID | None: ...
    async def select_incubation_asset(
        self, owner: str, reference: MethodRef, asset_id: UUID
    ) -> None: ...
    async def formal_method(
        self, owner: str, method_id: str, version: int
    ) -> dict[str, Any] | None: ...
    async def formal_variants_of_method(
        self, owner: str, method_id: str, version: int, *, public_only: bool = False
    ) -> list[dict[str, Any]]: ...
    async def insert_formal_validation(
        self, record: dict[str, Any]
    ) -> dict[str, Any]: ...
    async def insert_formal_method(self, record: dict[str, Any]) -> dict[str, Any]: ...
