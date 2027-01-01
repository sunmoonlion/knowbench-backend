"""Prepare one destination for a KnowBase locator. No turn, grant or expense."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.session_service import SessionService
from app.application.workbench.turn_models import TurnChoice
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import (
    ConversationChangeRefused,
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.turn_budget import TurnScene


class ReadingPin(BaseModel):
    kind: Literal["pages", "text"]
    rendition_no: int = Field(ge=1)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class FactPin(BaseModel):
    kind: Literal["table"]
    rendition_no: int = Field(ge=1)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    layer: Literal["raw", "standard"]
    row_id: UUID


class ReadingReference(BaseModel):
    reference: UUID
    purpose: TurnScene
    material_id: UUID
    version_no: int = Field(ge=1)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    rendition: ReadingPin | FactPin | None
    kind: Literal["lines", "table", "pages", "facts"]
    sheet: int | None = Field(ge=0)
    number: int = Field(ge=1)
    start: int | None = Field(ge=0)
    end: int | None = Field(gt=0)
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def coherent(self) -> "ReadingReference":
        if isinstance(self.rendition, FactPin):
            if self.kind != "facts" or any(
                v is not None for v in (self.sheet, self.start, self.end)
            ):
                raise ValueError("Select one complete record")
            return self
        if self.kind == "facts" or self.sheet is None:
            raise ValueError("Incomplete position")
        if self.start is None:
            if self.end is not None:
                raise ValueError("Incomplete range")
        elif self.end is None or self.end <= self.start or self.kind == "table":
            raise ValueError("Invalid range")
        expected = {"pages": "pages", "text": "lines"}
        if (self.rendition and self.kind != expected[self.rendition.kind]) or (
            not self.rendition and self.kind == "pages"
        ):
            raise ValueError("Invalid reading")
        return self


class ReadingDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    session_id: UUID | None = None
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    project_id: UUID | None = None
    question: str = Field(min_length=1, max_length=2000)
    model_choice: TurnChoice

    @model_validator(mode="after")
    def target(self) -> "ReadingDraft":
        if (self.session_id is None) != (self.expected_revision is None) or (
            self.session_id and self.project_id
        ):
            raise ValueError("Use the original revision or choose a new destination")
        return self


class Preparation(BaseModel):
    source: ReadingReference
    prepared: ReadingDraft | None


async def prepare(
    repo: WorkbenchStore,
    owner: str,
    source: ReadingReference,
    draft: ReadingDraft | None = None,
) -> Preparation:
    """Reading a receipt confers no right to use the source or its former destination."""
    ref = source.reference
    signature = digest(source.model_dump(mode="json"))
    async with repo.transaction():
        if draft:
            await repo.lock_turn_request(owner, "reading:" + str(ref))
        if source.expires_at <= datetime.now(UTC):
            raise NotFound("Reference expired")
        existing = await repo.reading_draft(owner, ref)
        if existing:
            if existing["source_digest"] != signature:
                raise StaleStateVersion("Original reading changed")
            saved = ReadingDraft.model_validate(existing["draft"])
            if draft and saved != draft:
                raise IdempotencyConflict("Reading already prepared")
            return Preparation(source=source, prepared=saved)
        if draft:
            choice = draft.model_choice
            if choice.platform_budget.scene != source.purpose:
                raise ConversationChangeRefused("Different purpose")
            service = SessionService(repo)
            if draft.session_id:
                sid = str(draft.session_id)
                row = await repo.get_session(
                    sid, owner_actor_id=owner, visible_only=True, for_update=True
                )
                if row["archived_at"] or row["kind"] != source.purpose:
                    raise NotFound("Conversation unavailable")
                if row["state_version"] != draft.expected_revision:
                    raise StaleStateVersion("Review the conversation")
                await service.assert_user_may_drive(sid, owner_actor_id=owner)
                await repo.require_clear_dispatch(sid)
                await service.preview_turn_models(owner, session_id=sid, choice=choice)
            else:
                await service.preview_turn_models(
                    owner,
                    kind=source.purpose,
                    project_id=str(draft.project_id) if draft.project_id else None,
                    choice=choice,
                )
            await repo.save_reading_draft(
                owner, ref, signature, source.expires_at, draft.model_dump(mode="json")
            )
        return Preparation(source=source, prepared=draft)
