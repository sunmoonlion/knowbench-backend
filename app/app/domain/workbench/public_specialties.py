"""A platform release or anonymous operation, never a personal installation."""

from datetime import datetime
from uuid import UUID

from pydantic import Field

from app.domain.workbench.capabilities import Strict
from app.domain.workbench.resource_catalog import (
    Classification,
    Kind,
    ResourceAffiliation,
    UnitKey,
)


class PublicTarget(UnitKey):
    kind: Kind
    source: str = Field(min_length=1, max_length=128)


class PublicEdit(ResourceAffiliation):
    target: PublicTarget
    expected_revision: int = Field(ge=0, strict=True)
    operation: UUID


class PublicChange(Classification):
    decided_at: datetime
    operation: UUID | None


class PublicReceipt(Strict):
    target: PublicTarget
    change: PublicChange


class PublicItem(Strict):
    target: PublicTarget
    name: str
    purpose: str
    version: str
    history: tuple[PublicChange, ...] = ()


class PublicPage(Strict):
    revision: str
    items: tuple[PublicItem, ...]
    total: int
