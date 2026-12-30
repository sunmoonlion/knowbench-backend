"""Resolve a reviewer's planned identity and price without loading a key or calling a model."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.instruction_requests import InstructionRoute
from app.domain.workbench.pricing import PriceList, PriceSource, resolve_prices
from app.domain.workbench.provider_url import validate_provider_base_url
from app.domain.workbench.review_routes import (
    ReviewGrant,
    ReviewRoute,
    ReviewRouteQuery,
    RouteKey,
    preview_routes,
)

type ReviewRequirement = Literal["isolated_reviewer", "different_model_family"]


@dataclass
class ReviewerChoices:
    routes: tuple[ReviewRoute, ...]
    grants: tuple[ReviewGrant, ...]
    tariffs: tuple[InstructionRoute, ...]
    prices: PriceSource
    default_provider: str
    default_model: str
    default_url: str

    async def choices(
        self,
        repo: WorkbenchStore,
        owner: str,
        requirement: ReviewRequirement = "isolated_reviewer",
        *,
        sandbox: str | None = None,
        producer_route: RouteKey | None = None,
        prices: PriceList | None = None,
    ) -> dict[str, Any]:
        try:
            default = RouteKey(provider=self.default_provider, model=self.default_model)
            producer = default
        except ValidationError:
            default = producer = None
        if producer_route is not None:
            producer = producer_route
        if prices is None:
            prices = await resolve_prices(self.prices)
        preview = preview_routes(
            ReviewRouteQuery(requirement=requirement, producer=producer),
            self.routes,
            default,
            prices,
        )
        grants = {
            (str(g.credential_id), g.provider, g.model, g.base_url) for g in self.grants
        }
        options = []
        credentials = await repo.list_credentials(owner)
        for route in preview.candidates:
            for cred in credentials:
                if (
                    cred["status"] != "active"
                    or cred["provider"] != route.provider
                    or route.model not in cred["model_names"]
                ):
                    continue
                if (
                    sandbox
                    and cred["sandbox_id"]
                    and str(cred["sandbox_id"]) != str(sandbox)
                ):
                    continue
                url = cred["base_url"] or (
                    self.default_url if route.provider == self.default_provider else ""
                )
                try:
                    url = validate_provider_base_url(url)
                except ValueError:
                    continue
                pin = {
                    "credential_id": str(cred["id"]),
                    "provider": route.provider,
                    "model": route.model,
                }
                default_account = (route.provider, route.model, url) == (
                    self.default_provider,
                    self.default_model,
                    self.default_url.rstrip("/"),
                )
                if (
                    not default_account
                    and (pin["credential_id"], route.provider, route.model, url)
                    not in grants
                ):
                    continue
                tariff = next(
                    (
                        t
                        for t in self.tariffs
                        if (t.provider, t.model, t.base_url)
                        == (route.provider, route.model, url)
                    ),
                    None,
                )
                quote = tariff.quote(prices) if tariff else None
                options.append(
                    {
                        "pin": pin,
                        "family": route.family,
                        "destination": url + "/responses",
                        "price_as_of": quote["as_of"] if quote else preview.price_as_of,
                        "currency": preview.currency,
                        "quote": quote,
                    }
                )
        family = next(
            (
                r.family
                for r in self.routes
                if producer
                and (r.provider, r.model) == (producer.provider, producer.model)
            ),
            None,
        )
        return {
            "producer": {**producer.model_dump(), "family": family}
            if producer
            else None,
            "options": options,
            "gap": preview.catalog_gap
            or (None if options else "connection_unavailable"),
        }
