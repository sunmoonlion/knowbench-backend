"""Fixed prices for the recorded 2026-10-04 usage samples only."""

from decimal import Decimal

from app.domain.workbench.pricing import Price, PriceList

SAMPLE_RATE = Price(
    Decimal(20),
    Decimal(2),
    Decimal(20),
    Decimal(100),
    "https://platform.kimi.com/docs/pricing/chat-k3",
    "2026-10-04",
)
SAMPLE_PRICES = PriceList("2026-10-04", "CNY", {("kimi", "kimi-k3"): SAMPLE_RATE})
