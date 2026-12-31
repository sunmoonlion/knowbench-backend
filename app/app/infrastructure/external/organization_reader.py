"""Retrieve the live excerpt at execution and again before the model request."""

from app.application.errors.exceptions import AppException
from app.domain.organization_delivery import EXCERPT, Excerpt, Release
from app.domain.workbench.capabilities import CapabilityError
from app.infrastructure.external.service_client import ServiceClient, service_relation


async def read_excerpt(request: Release) -> Excerpt:
    binding = service_relation("knowbase", "organization-read")
    if not binding:
        raise CapabilityError("Missing library reader")
    try:
        status, body = await ServiceClient(binding, timeout=5).request(
            "POST",
            EXCERPT,
            json=request.model_dump(mode="json"),
        )
        if status == 200:
            return Excerpt.model_validate(body)
    except (ValueError, AppException):
        raise CapabilityError("Library excerpt unavailable") from None
    raise CapabilityError("Unexpected library response")
