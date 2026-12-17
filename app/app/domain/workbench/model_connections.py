"""A connection is a versioned recipient. A credential authorizes only one recipient."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.domain.workbench.provider_url import validate_provider_base_url
from app.domain.workbench.review_routes import Identifier

# Capture the order at read time. The boundary row may move between pages.
_TIME = "%Y%m%d%H%M%S%f"


def encode_position(when: datetime, key: UUID) -> str:
    return when.astimezone(UTC).strftime(_TIME) + "." + key.hex


def decode_position(cursor: str) -> tuple[datetime, UUID]:
    when, key = cursor.split(".")
    return datetime.strptime(when, _TIME).replace(tzinfo=UTC), UUID(hex=key)


def _valid_position(cursor: str) -> str:
    if encode_position(*decode_position(cursor)) != cursor:
        raise ValueError("Invalid connection position")
    return cursor


ConnectionCursor = Annotated[
    str, Field(pattern=r"^[0-9]{20}\.[a-f0-9]{32}$"), AfterValidator(_valid_position)
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


State = Literal["active", "unverified", "revoked"]
Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]
Provider = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Secret = Annotated[SecretStr, Field(min_length=8, max_length=512)]


class Recipient(Strict):
    operation: UUID
    connection_name: Label
    provider: Provider
    model_names: list[Identifier] = Field(min_length=1, max_length=64)
    sandbox_id: UUID | None = None
    base_url: str | None = Field(default=None, max_length=512)
    api_key: Secret | None = None

    @field_validator("model_names")
    @classmethod
    def models(cls, values: list[str]):
        return list(dict.fromkeys(values))

    @field_validator("base_url")
    @classmethod
    def address(cls, value: str | None):
        if not value or not value.strip():
            return None
        try:
            return validate_provider_base_url(value)
        except ValueError:
            raise ValueError("Invalid model recipient") from None

    @model_validator(mode="after")
    def valid(self):
        if self.api_key is not None:
            secret = self.api_key.get_secret_value()
            if any(
                c.isspace() or not c.isprintable() or c in "*•…●" for c in secret
            ) or any(
                secret in field
                for field in (
                    self.provider,
                    self.connection_name,
                    self.base_url or "",
                    *self.model_names,
                )
            ):
                raise ValueError("Use the original key in the secret field only")
        return self


class CreateConnection(Recipient):
    @model_validator(mode="after")
    def supplied(self):
        if self.api_key is None:
            raise ValueError("Connection key required")
        return self


class Revision(Strict):
    operation: UUID
    revision: int = Field(strict=True, ge=1)
    basis: str = Field(pattern=r"^[a-f0-9]{64}$")


class EditConnection(Recipient, Revision):
    pass
