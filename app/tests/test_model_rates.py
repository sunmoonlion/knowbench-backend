"""Only current prices for this provider may form a new quote."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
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
    current = await catalog.model_prices()
    if issue != "new":
        assert not current.models
        return
    assert current.of("one", "a").source == rid and current.of("two", "a") is None


async def test_old_turn_reuses_evidence_even_if_a_new_offer_exists():
    from dataclasses import replace
    from decimal import Decimal

    from pricing_fixture import SAMPLE_PRICES, SAMPLE_RATE

    runner = Runner(
        None, connector=None, runner_id="r", publisher=None, prices=SAMPLE_PRICES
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
