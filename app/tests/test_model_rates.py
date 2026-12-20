"""Only current prices for this provider may form a new quote."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.application.workbench.runner import Runner, SandboxLink
from app.domain.workbench.pricing import conversation_usage
from app.infrastructure.external import model_rates as catalog


@pytest.mark.parametrize(
    "issue",
    [
        "stale",
        "future",
        "expired",
        "mismatch",
        "missing",
        "wrong_provider",
        "currency",
        "connection",
        "new",
        "maintenance",
    ],
)
async def test_current_price_scope(monkeypatch, issue):
    clock = datetime.now(UTC)
    rid = str(uuid4())
    options = SimpleNamespace(
        workbench_sandbox_model_provider="one",
        workbench_sandbox_model="a",
        workbench_instruction_routes=[SimpleNamespace(provider="two", model="a")],
        workbench_review_routes=[],
    )
    monkeypatch.setattr(catalog, "get_settings", lambda: options)

    async def request(method, path, *, json):
        assert method == "POST" and path == "/api/internal/v1/billing/model-rates"
        assert json["connection"] == (
            "platform" if issue == "maintenance" else "personal_external"
        )
        assert json["models"] == [dict(provider=p, model="a") for p in ("one", "two")]
        checked = clock + timedelta(
            seconds={"stale": -20, "future": 10, "expired": -4}.get(issue, 0)
        )
        tariff = dict(
            id=rid,
            version=1,
            key=json["models"][int(issue == "wrong_provider")],
            starts_at=(clock - timedelta(days=1)).isoformat(),
            ends_at=(clock - timedelta(seconds=1)).isoformat()
            if issue == "expired"
            else None,
            rates=dict(
                unit="million_tokens",
                input="1",
                cached_input="1",
                cache_write="1",
                output="3",
            ),
        )
        if issue == "currency":
            json["currency"] = "USD"
        if issue == "connection":
            json["connection"] = "platform"
        if issue == "mismatch":
            json["models"][1] = {"provider": "another", "model": "b"}
        return 200, dict(
            query=json,
            checked_at=checked.isoformat(),
            prices=[tariff] if issue == "missing" else [tariff, None],
        )

    monkeypatch.setattr(catalog, "client", lambda: SimpleNamespace(request=request))
    current = (
        await catalog.model_prices(connection="platform")
        if issue == "maintenance"
        else await catalog.model_prices()
    )
    if issue not in ("new", "maintenance"):
        assert not current.models
        return
    price = current.of("one", "a")
    assert price and price.source == rid and current.of("two", "a") is None


async def test_old_turn_reuses_evidence_even_if_a_new_offer_exists():
    from dataclasses import replace
    from decimal import Decimal

    from pricing_fixture import SAMPLE_PRICES, SAMPLE_RATE

    runner = Runner(
        Mock(), connector=Mock(), runner_id="r", publisher=Mock(), prices=SAMPLE_PRICES
    )
    link = SandboxLink(runner, {"id": "s"})
    link.models["t"] = "kimi-k3"
    history = []
    events = []
    for n, turn in enumerate(("one", "one", "two"), 1):
        event = await link.priced(
            "thread/tokenUsage/updated",
            dict(
                threadId="t",
                turnId=turn,
                tokenUsage=dict(
                    last=dict(inputTokens=1000), total=dict(inputTokens=n * 1000)
                ),
            ),
            history=history,
        )
        assert event is not None
        cost = event["cost"]
        history.insert(
            0,
            dict(
                turn_id=turn,
                report=event["tokenUsage"],
                call_tokens=cost["call_tokens"],
                price=cost["price"],
            ),
        )
        events.append(dict(payload=event))
        runner.prices = replace(
            SAMPLE_PRICES,
            models={
                ("kimi", "kimi-k3"): replace(
                    SAMPLE_RATE, input=Decimal("10"), source="new"
                )
            },
        )
    assert [e["payload"]["cost"]["call"] for e in events] == [
        "0.020000",
        "0.020000",
        "0.010000",
    ]
    result = conversation_usage(events)
    assert result["cost"] == "0.050000"
    assert [turn["cost"] for turn in result["turns"]] == ["0.040000", "0.010000"]
    events[0]["payload"]["cost"]["currency"] = None
    assert conversation_usage(events)["cost"] is None


async def test_meter_requests_only_actual_provider_and_retains_unpriced_turn(
    monkeypatch,
):
    requests = []
    rid = str(uuid4())

    async def request(method, path, *, json):
        requests.append(json["models"])
        key = json["models"][0]
        clock = datetime.now(UTC)
        return 200, dict(
            query=json,
            checked_at=clock.isoformat(),
            prices=[
                None
                if len(requests) == 1
                else dict(
                    id=rid,
                    version=2,
                    key=key,
                    starts_at=(clock - timedelta(days=1)).isoformat(),
                    ends_at=None,
                    rates=dict(
                        unit="million_tokens",
                        input="2",
                        cached_input="1",
                        cache_write="1",
                        output="3",
                    ),
                )
            ],
        )

    monkeypatch.setattr(catalog, "client", lambda: SimpleNamespace(request=request))
    runner = Runner(
        Mock(),
        connector=Mock(),
        runner_id="r",
        publisher=Mock(),
        prices=catalog.model_prices,
    )
    link = SandboxLink(runner, {"id": "s"})
    link.provider = "personal"
    link.models["t"] = "my-model:7b"
    history, costs = [], []
    for n, turn in enumerate(("a", "a", "b"), 1):
        event = await link.priced(
            "thread/tokenUsage/updated",
            dict(
                threadId="t",
                turnId=turn,
                tokenUsage=dict(
                    last=dict(inputTokens=1000), total=dict(inputTokens=n * 1000)
                ),
            ),
            history=history,
        )
        assert event is not None
        cost = event["cost"]
        history.insert(
            0,
            dict(
                turn_id=turn,
                report=event["tokenUsage"],
                call_tokens=cost["call_tokens"],
                price=cost["price"],
            ),
        )
        costs.append(cost)
    assert requests == [[{"provider": "personal", "model": "my-model:7b"}]] * 2
    assert [cost["call"] for cost in costs] == [None, None, "0.002000"]
    assert costs[2]["price"]["source"] == rid
