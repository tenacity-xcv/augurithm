"""Price table and cost calculation. Prices are USD per million tokens.

Source: https://platform.claude.com/docs/en/about-claude/pricing (read 2026-11-29).
If a model is missing here the bot refuses to use it rather than guessing a price.
"""

from __future__ import annotations

from dataclasses import dataclass

WEB_SEARCH_USD_PER_REQUEST = 0.01  # $10 per 1,000 searches; web fetch has no extra charge


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_write_5m: float
    cache_read: float
    # Some models switch to a higher price list above a prompt-length threshold.
    long_threshold: int | None = None
    long: "Price | None" = None


PRICES: dict[str, Price] = {
    "claude-fable-5-2": Price(8.0, 40.0, 10.0, 0.20),
    "claude-opus-5-5": Price(4.0, 20.0, 5.0, 0.20),
    "claude-sonnet-5-5": Price(2.0, 10.0, 2.50, 0.10),
    "claude-haiku-5-5": Price(
        0.10,
        0.50,
        0.125,
        0.01,
        long_threshold=100_000,
        long=Price(0.50, 2.50, 0.625, 0.05),
    ),
}


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    web_searches: int = 0
    web_fetches: int = 0
    thinking_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.web_searches += other.web_searches
        self.web_fetches += other.web_fetches
        self.thinking_tokens += other.thinking_tokens

    def as_dict(self) -> dict[str, int]:
        return {
            "in": self.input_tokens,
            "out": self.output_tokens,
            "cw": self.cache_write_tokens,
            "cr": self.cache_read_tokens,
            "search": self.web_searches,
            "fetch": self.web_fetches,
            "think": self.thinking_tokens,
        }


def price_for(model: str) -> Price:
    try:
        return PRICES[model]
    except KeyError as exc:
        raise KeyError(
            f"no price known for model {model!r}; add it to bot/pricing.py before using it"
        ) from exc


def cost_usd(model: str, usage: Usage) -> float:
    """Cost of one API request. Thinking tokens are already part of output_tokens."""
    price = price_for(model)
    if price.long is not None and price.long_threshold is not None:
        if usage.prompt_tokens > price.long_threshold:
            price = price.long
    tokens = (
        usage.input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_write_tokens * price.cache_write_5m
        + usage.cache_read_tokens * price.cache_read
    ) / 1_000_000
    return tokens + usage.web_searches * WEB_SEARCH_USD_PER_REQUEST
