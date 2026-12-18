"""Browser contracts for service intake. No account or connection payloads."""

import ipaddress
import re
from datetime import datetime
from typing import Annotated, Literal, Self
from urllib.parse import unquote, urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.workbench.capability_contract import BrowserScope, LocalScope

State = Literal["submitted", "reviewing", "accepted", "declined"]
Queue = Literal["mine", "unclaimed", "decided", "accepted", "assigned"]
Command = Literal["claim", "transfer", "accept", "decline", "link"]
Role = Literal["knowbench.integration", "knowbench.manager", "knowbench.operations"]
Availability = Literal["pending", "connectable", "stopped", "unknown"]
Short = Annotated[str, Field(min_length=1, max_length=100)]
Note = Annotated[str, Field(min_length=1, max_length=600)]
Revision = Annotated[int, Field(strict=True, ge=1, le=9007199254740991)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Submission(Strict):
    operation_id: UUID
    name: Short
    documentation: str = Field(min_length=10, max_length=1024)

    @field_validator("name")
    @classmethod
    def readable_name(cls, value: str) -> str:
        if (
            not value.isprintable()
            or "://" in value
            or re.search(r"(?i)(?:bearer\s|(?:secret|key|token)\s*[:=])", value)
        ):
            raise ValueError("Provide only a public service name")
        return value

    @field_validator("documentation")
    @classmethod
    def public_address(cls, value: str) -> str:
        # Reference text only. This field is never fetched or used as an endpoint.
        parts = urlsplit(value)
        host = (parts.hostname or "").rstrip(".").lower()
        decoded = unquote(value, errors="strict")
        if (
            parts.scheme not in ("http", "https")
            or parts.username is not None
            or "@" in parts.netloc
            or parts.port not in (None, 80, 443)
            or not host
            or "." not in host
            or host.endswith(
                (
                    ".internal",
                    ".local",
                    ".localhost",
                    ".lan",
                    ".svc",
                    ".cluster.local",
                    ".home.arpa",
                )
            )
            or not value.isprintable()
            or not decoded.isprintable()
            or "\\" in decoded
            or re.search(r"[\s%]", decoded)
            or "%" in parts.netloc
            or re.search(
                r"(?i)(?:^|[/#?&;.:=_-])(?:access[_-]?key|api[_-]?key|x-amz-[\w-]+|x-goog-[\w-]+|signature|signed|sig|token|key|credential|secret|session|password|expires?|bearer|jwt|ticket|code|sas|se|policy)(?:$|[/#?&;.:=_-])",
                decoded,
            )
            or re.search(
                r"(?i)(?:^|[?#&;])(?:auth(?:orization)?|x-auth|oauth|state)[=:/]",
                decoded,
            )
            or re.search(r"[A-Za-z0-9_-]{48,}", decoded)
        ):
            raise ValueError(
                "Use a public documentation URL without credentials or signatures"
            )
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if host.rsplit(".", 1)[-1].isdecimal() or not all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part)
                for part in host.encode("idna").decode("ascii").split(".")
            ):
                raise ValueError("Invalid public hostname") from None
        else:
            if not address.is_global:
                raise ValueError("Private addresses are not public documentation")
        return value


class Review(Strict):
    operation_id: UUID
    revision: Revision
    action: Command
    target: UUID | None = None
    internal_note: Note | None = None
    public_reason: Note | None = None
    service_id: UUID | None = None
    service_revision: Revision | None = None
    service_basis: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def exact_fields(self) -> Self:
        required = {
            "claim": set(),
            "transfer": {"internal_note", "target"},
            "accept": {"internal_note", "public_reason"},
            "decline": {"internal_note", "public_reason"},
            "link": {
                "service_id",
                "internal_note",
                "service_revision",
                "service_basis",
            },
        }[self.action]
        present = {
            k
            for k in (
                "target",
                "internal_note",
                "public_reason",
                "service_id",
                "service_revision",
                "service_basis",
            )
            if getattr(self, k) is not None
        }
        if required != present:
            raise ValueError("Review the fields for this step")
        return self


class Receipt(Strict):
    request_id: UUID
    operation_id: UUID
    revision: int
    action: Literal["submit", "claim", "transfer", "accept", "decline", "link"]


class RequestSummary(Strict):
    request_id: UUID
    revision: int
    name: str
    documentation: str
    submitted_at: datetime
    state: State
    public_reason: str | None


class Mine(RequestSummary):
    availability: Availability | None
    service_id: UUID | None


class StaffItem(RequestSummary):
    applicant: UUID
    reviewer: UUID | None
    internal_note: str | None
    service_id: UUID | None
    actions: list[Command]


class Cursor(Strict):
    submitted_at: datetime
    request_id: UUID


class PersonalPage(Strict):
    items: list[Mine]
    cursor: Cursor | None


class Desk(Strict):
    items: list[StaffItem]
    cursor: Cursor | None


class Reviewer(Strict):
    actor_id: UUID
    name: str


class BrowserReview(BrowserScope):
    operation: str
    revision: str
    policy_digest: str


class LocalReview(LocalScope):
    operation: str
    revision: str
    policy_digest: str


class ServiceChoice(Strict):
    lookup_operations: list[BrowserReview | LocalReview] = Field(default_factory=list)
    service_id: UUID
    revision: Revision
    name: str
    provider: str
    purpose: str
    environment: str
    audience: Literal["personal", "restricted"]
    authentication: list[str]
    endpoint: str
    basis: str
    status: Literal["pending", "checking", "ready", "failed", "unknown", "stopped"]
    attempt: UUID | None
    fault: str | None
    public_status: (
        Literal["fetching", "complete", "login", "incomplete", "unknown", "stale"]
        | None
    )
    public_count: int | None
    checked_at: datetime | None


DeploymentAction = Literal["check", "stop", "retry", "verify"]


class Deployment(Strict):
    operation_id: UUID
    service_id: UUID
    revision: Revision
    basis: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_revision: Revision
    action: DeploymentAction
    previous_attempt: UUID | None = None


class DeploymentReceipt(Strict):
    service_id: UUID
    revision: Revision
    operation_id: UUID
    attempt: UUID
    action: DeploymentAction
