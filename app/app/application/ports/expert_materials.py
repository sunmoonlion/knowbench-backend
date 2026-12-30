"""Read just the authorized versions for an expert preparation or a follow-up."""

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

type MaterialToken = Callable[[], Awaitable[str]]


class DutyOutputs(Protocol):
    async def find_output(
        self,
        *,
        beneficiary: str,
        task_ref: str,
        run_ref: str,
        name: str,
        require_available: bool = False,
    ) -> dict[str, Any]: ...


class ExpertMaterials(DutyOutputs, Protocol):
    async def preparation_shelf(self, user_token: str) -> list[dict[str, Any]]: ...
    async def preparation_material(
        self, user_token: str, material_id: str, requested_versions: set[int]
    ) -> tuple[str | None, set[tuple[int, str]]]: ...
    async def is_converted_output(
        self, user_token: str, selected: dict[str, Any], released: dict[str, Any]
    ) -> bool: ...
