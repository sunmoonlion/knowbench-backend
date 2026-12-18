"""Reviewed service identities. A configured endpoint alone never authorizes a user."""

from typing import Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.workbench.capabilities import digest


class McpService(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    service_id: UUID
    revision: int = Field(ge=1, strict=True, le=9007199254740991)
    environment: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")
    provider: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    purpose: str = Field(min_length=1, max_length=500)
    url: str = Field(min_length=8, max_length=1000)
    audience: Literal["personal", "restricted", "supply"]
    allowed_actors: tuple[UUID, ...] = Field(default=(), max_length=1000, repr=False)
    authentication: tuple[Literal["none", "bearer", "oauth"], ...] = Field(
        min_length=1, max_length=2
    )
    browser_digest: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )
    account_url: str | None = Field(
        default=None, max_length=1000, exclude_if=lambda v: v is None
    )
    provider_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,63}$")

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        parsed = urlsplit(self.url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.port not in (443, None)
            or not self.url.isascii()
            or any(c.isspace() for c in self.url)
            or "\\" in self.url
            or not self.url.isprintable()
        ):
            raise ValueError(
                "MCP endpoints must be reviewed HTTPS URLs without credentials"
            )
        if self.execution and (
            self.authentication != ("none",) or self.audience == "supply"
        ):
            raise ValueError(
                "A fresh cloud browser has no personal provider credentials"
            )
        if self.account_url is not None:
            account = urlsplit(self.account_url)
            if (
                "bearer" not in self.authentication
                or account.scheme != "https"
                or account.netloc != parsed.netloc
                or account.query
                or account.fragment
                or not account.path.strip("/")
                or account.path == parsed.path
                or not self.account_url.isascii()
                or not self.account_url.isprintable()
                or " " in self.account_url
                or chr(92) in self.account_url
            ):
                raise ValueError("Use a reviewed, same-origin bearer account endpoint")
        if bool(self.allowed_actors) != (self.audience == "restricted"):
            raise ValueError("Only restricted services specify personal eligibility")
        if len(set(self.authentication)) != len(self.authentication):
            raise ValueError("Duplicate MCP authentication type")
        if "oauth" in self.authentication:
            if not self.provider_id or len(self.authentication) != 1:
                raise ValueError("OAuth connections require their registered provider")
        elif self.provider_id:
            raise ValueError("Unexpected OAuth provider")
        return self

    @property
    def execution(self):
        return "cloud_browser" if self.browser_digest else None

    def binding(self):
        return dict(service_id=str(self.service_id), service_revision=self.revision)

    def permits(self, owner) -> bool:
        return self.audience == "personal" or (
            self.audience == "restricted" and UUID(str(owner)) in self.allowed_actors
        )

    @property
    def fingerprint(self) -> str:
        return digest(self.model_dump(mode="json"))


def browser_digest(operations):
    """Seal the approved tool policies, driver versions and page controls into the service version."""
    return digest(sorted(op.policy_digest for op in operations))


def verify_registry(services, environment, providers, operations):
    by_id = {s.service_id: s for s in services}
    by_url = {s.url: s for s in services}
    if len(by_id) != len(services) or len(by_url) != len(services):
        raise ValueError("Duplicate MCP service identity or endpoint")
    if any(s.environment != environment for s in services):
        raise ValueError("MCP service belongs to a different environment")
    expected = {s.url: s.provider_id for s in services if s.provider_id}
    oauth = {p.service_url: p.provider_id for p in providers if p.protocol == "mcp"}
    if expected != oauth or any(
        p.service_url in by_url for p in providers if p.protocol != "mcp"
    ):
        raise ValueError("OAuth providers and reviewed MCP services must match")
    for spec in services:
        ops = [op for op in operations if op.service_url == spec.url]
        if (
            spec.execution
            and not ops
            or any(bool(op.browser) != bool(spec.execution) for op in ops)
        ):
            raise ValueError("A browser site cannot also be an HTTP MCP endpoint")
        if spec.execution and (
            len(ops) > 100 or len({op.browser.inventory for op in ops}) != 1
        ):
            raise ValueError("Use one version of the browser tools per site")
        if spec.execution and browser_digest(ops) != spec.browser_digest:
            raise ValueError(
                "Browser policy or inventory changed without service review"
            )
    if any(op.service_url not in by_url for op in operations):
        raise ValueError(
            "Operation endpoint is not in the reviewed MCP service registry"
        )


def current_service(directory, detail):
    if not detail.get("service_id"):
        return None
    service = directory.get(UUID(detail["service_id"]))
    if (
        not service
        or service.revision != detail.get("service_revision")
        or detail.get("url") != service.url
        or detail.get("auth") not in service.authentication
        or service.provider_id != (detail.get("oauth") or {}).get("provider_id")
    ):
        return None
    return service
