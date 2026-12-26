"""Services used at the capability boundary. No provider implementation is imported."""

from typing import Any, Protocol

from app.application.ports.environments import CheckExecutor
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ScriptEnvironment,
)


class MethodMarket(Protocol):
    async def eligible_formal_refs(
        self, subject: str, references: list[dict]
    ) -> set[MethodRef]: ...


class SkillSource(Protocol):
    async def fetch(self, url: str) -> dict[str, Any]: ...


class ScriptExecutor(CheckExecutor, Protocol):
    async def offers(self, image: ProgramImage | ScriptEnvironment) -> bool: ...
    async def stop_metered(self, owner: str, run: str) -> object: ...
