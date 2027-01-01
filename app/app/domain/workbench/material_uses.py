"""Material receipt details shared by the original commission and its approval."""

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MaterialWithdrawal(Strict):
    operation_id: UUID
    revision: int = Field(ge=1, strict=True)
    preview_id: UUID


class SignedUse(Strict):
    grant_id: UUID
    revision: int = Field(strict=True, ge=1)
    state: Literal["active", "revoked", "expired"]
    expires_at: AwareDatetime
    revoked_at: AwareDatetime | None
    withdrawal_id: UUID | None
    preview_id: UUID
    in_flight: int = Field(strict=True, ge=0)
    released: int = Field(strict=True, ge=0)

    @model_validator(mode="after")
    def check_end(self) -> Self:
        if (self.state == "revoked") != (self.revoked_at is not None) or (
            self.withdrawal_id is not None and self.state != "revoked"
        ):
            raise ValueError("Incomplete revocation evidence")
        return self


class RunUse(SignedUse):
    material_id: UUID
    version_no: int = Field(strict=True, ge=1)
    reference: str = Field(min_length=1)
    process: Literal["session", "delegation"]
    scope: Literal["content", "format"]
    other_items: int = Field(strict=True, ge=0)
    independent: int = Field(strict=True, ge=0)


class MethodNode(Strict):
    call_id: UUID
    method_id: UUID
    definition_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    version: int | None = Field(ge=1, strict=True)


class MethodRead(Strict):
    task_id: UUID
    material_id: UUID
    version_no: int = Field(strict=True, ge=1)
    purpose: str = Field(min_length=1, max_length=2000)
    path: tuple[MethodNode, ...] = Field(min_length=1, max_length=16)


class MethodReceipt(SignedUse):
    method_call_id: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    read: MethodRead

    @model_validator(mode="after")
    def check_path(self) -> Self:
        calls = [node.call_id for node in self.read.path]
        if self.method_call_id != calls[-1] or len(set(calls)) != len(calls):
            raise ValueError("Missing or ambiguous method call")
        return self


class MethodPreview(Strict):
    expires_at: AwareDatetime
    caller: Literal["model", "host"]
    subject_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    material_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    read: MethodRead
    receipt: MethodReceipt | None = None


class MaterialUse(Strict):
    kind: Literal["expert", "work", "chat"]
    project_id: UUID | None
    session_id: UUID
    commission_id: UUID | None
    task_id: UUID | None
    closed: bool
    receipt: RunUse | MethodReceipt
