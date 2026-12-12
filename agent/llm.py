"""The only place DayPilot calls Claude."""

from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from typing import Any, Final, Protocol

import anthropic
from django.conf import settings

# USD per million tokens: (input, output, cache read). Cache writes cost 1.25x input.
_PRICES: Final = {
    "claude-opus-5-5": (Decimal("4"), Decimal("20"), Decimal("0.20")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10"), Decimal("0.20")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50"), Decimal("0.01")),
}
# Models that accept server-side refusal fallbacks (`fallbacks: "default"`).
_FALLBACK_MODELS: Final = {
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-opus-5",
    "claude-fable-5-1",
}


@dataclass(frozen=True)
class Usage:
    """Token counts for one model call."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int

    def cost(self, model: str) -> Decimal:
        """Returns the call's price in USD, or 0 for a model with no known price."""
        if model not in _PRICES:
            return Decimal(0)
        inp, out, read = _PRICES[model]
        total = (
            self.input_tokens * inp
            + self.cache_write_tokens * inp * Decimal("1.25")
            + self.cache_read_tokens * read
            + self.output_tokens * out
        )
        return total / 1_000_000


@dataclass(frozen=True)
class ModelTurn:
    """One assistant turn, with content kept as plain dicts so it can be stored and replayed."""

    content: list[dict[str, Any]]
    stop_reason: str
    model: str
    usage: Usage


class ModelFn(Protocol):
    """Signature of `call_model`; evals and tests pass a scripted stand-in."""

    def __call__(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelTurn: ...


@cache
def _client() -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY or None, max_retries=3)


def call_model(
    *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
) -> ModelTurn:
    """Sends one Messages API request and returns the assistant turn.

    The system prompt and the conversation are cached, so each step of a run
    re-reads the earlier steps at the cache price. Refusals fall back to another
    model server-side where the model supports it.

    Raises:
        anthropic.APIError: The request failed after the SDK's retries.
    """
    model = settings.AGENT_MODEL
    extra: dict[str, Any] = {}
    if model in _FALLBACK_MODELS:
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    response = _client().beta.messages.create(
        model=model,
        max_tokens=16000,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=messages,
        tools=tools,
        cache_control={"type": "ephemeral"},
        output_config={"effort": settings.AGENT_EFFORT},
        **extra,
    )
    usage = response.usage
    return ModelTurn(
        content=[block.to_dict() for block in response.content],
        stop_reason=response.stop_reason or "end_turn",
        model=response.model,
        usage=Usage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_input_tokens or 0,
            cache_write_tokens=usage.cache_creation_input_tokens or 0,
        ),
    )
