"""Token prices, used to turn Usage into dollars.

List prices in USD per 1M tokens, checked 2026-11. Verify against the
provider's pricing page before relying on them. Cache writes are 1.25x input
(5-minute TTL), cache reads 0.1x. Haiku 5.5 is priced higher above 100K-token
prompts; we never send prompts that large.
"""

from __future__ import annotations

from dataclasses import dataclass

from .base import Usage


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float
    cache_write: float


PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(input=0.10, output=0.50, cache_read=0.01, cache_write=0.125),
    "claude-sonnet-5-5": Price(input=2.00, output=10.00, cache_read=0.10, cache_write=2.50),
    "claude-opus-5-5": Price(input=4.00, output=20.00, cache_read=0.20, cache_write=5.00),
}


def cost_usd(model: str, usage: Usage) -> float | None:
    """Dollar cost of `usage` on `model`, or None if the model's price is unknown."""
    price = PRICES.get(model)
    if price is None:
        return None
    return (
        usage.input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_read_input_tokens * price.cache_read
        + usage.cache_creation_input_tokens * price.cache_write
    ) / 1_000_000
