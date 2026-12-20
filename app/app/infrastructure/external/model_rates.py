"""KnowBench may read effective model prices. It cannot set prices or access funds."""

from datetime import UTC, datetime
from functools import lru_cache
from typing import Literal

from app.application.errors.exceptions import AppException
from app.domain.model_rates import Catalog, ModelKey, Query
from app.domain.workbench.ai_roles import DEFAULT_MODEL
from app.domain.workbench.pricing import ModelPair, PriceList, from_catalog
from app.infrastructure.external.service_client import ServiceClient, service_relation
from core.config import get_settings


@lru_cache(maxsize=1)
def client():
    relation = service_relation("knowservice", "model-rates")
    return ServiceClient(relation, timeout=5) if relation else None


def configured_models() -> set[ModelPair]:
    settings = get_settings()
    keys = {
        (
            settings.workbench_sandbox_model_provider or DEFAULT_MODEL.provider,
            settings.workbench_sandbox_model or DEFAULT_MODEL.model,
        )
    }
    keys.update((r.provider, r.model) for r in settings.workbench_instruction_routes)
    keys.update((r.provider, r.model) for r in settings.workbench_review_routes)
    return keys


async def model_prices(
    key: ModelPair | None = None,
    *,
    connection: Literal["personal_external", "platform"] = "personal_external",
) -> PriceList:
    # Lack of a verified catalog blocks new bounded model quotes. Usage queries
    # and previously accepted receipts do not depend on this network call.
    missing = PriceList("", "CNY", {})
    keys = {key} if key is not None else configured_models()
    try:
        service = client()
        if not service:
            return missing
        query = Query(
            models=tuple(ModelKey(provider=p, model=m) for p, m in sorted(keys)),
            currency="CNY",
            connection=connection,
        )
        status, body = await service.request(
            "POST",
            "/api/internal/v1/billing/model-rates",
            json=query.model_dump(mode="json"),
        )
        if status != 200:
            return missing
        catalog = Catalog.model_validate(body)
        now = datetime.now(UTC)
        age = (now - catalog.checked_at).total_seconds()
        if (
            catalog.query != query
            or not -5 <= age <= 15
            or any(r and r.ends_at and r.ends_at <= now for r in catalog.prices)
        ):
            return missing
        return from_catalog(catalog)
    except (AppException, ValueError):
        return missing
