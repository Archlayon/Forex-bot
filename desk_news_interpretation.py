"""LLM-based news headline interpretation for trade gating.

Replaces the crude keyword-matching news filter with actual semantic understanding
via the local Ollama model. Each headline is classified as:
- BULLISH / BEARISH / NEUTRAL for the specific currency pair
- IMPACT_LEVEL: high / medium / low
- CONFIDENCE: 0-100

The ChallengeAgent then uses this to decide whether a headline should block an entry,
instead of blocking everything that contains words like "rate", "inflation", etc.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Sequence

from local_llm_advisor import LocalLLMReviewer


@dataclass(frozen=True)
class NewsInterpretation:
    """Result of LLM news interpretation for a single headline."""

    headline: str
    symbol: str
    direction: str  # "BULLISH", "BEARISH", "NEUTRAL"
    impact: str  # "high", "medium", "low"
    confidence: int  # 0-100
    reasoning: str
    should_block: bool  # True if this headline should block entries


def interpret_news_headlines(
    reviewer: LocalLLMReviewer,
    symbol: str,
    headlines: Sequence[str],
    *,
    base_currency: str = "USD",
    quote_currency: str = "GBP",
) -> tuple[NewsInterpretation, ...]:
    """Interpret a list of headlines using the local LLM.

    Returns interpretations sorted by impact (high first).
    If the LLM is disabled or unavailable, falls back to permissive (no blocks).
    """
    if not reviewer.enabled:
        return ()

    interpretations: list[NewsInterpretation] = []

    for headline in headlines:
        if not headline.strip():
            continue
        interp = _interpret_single(reviewer, symbol, headline, base_currency, quote_currency)
        if interp is not None:
            interpretations.append(interp)

    # Sort by impact then confidence
    impact_order = {"high": 0, "medium": 1, "low": 2}
    interpretations.sort(
        key=lambda i: (impact_order.get(i.impact, 99), -i.confidence)
    )
    return tuple(interpretations)


def _interpret_single(
    reviewer: LocalLLMReviewer,
    symbol: str,
    headline: str,
    base_currency: str,
    quote_currency: str,
) -> NewsInterpretation | None:
    """Interpret a single headline via the LLM."""
    setup = {
        "symbol": symbol,
        "headline": headline,
        "base_currency": base_currency,
        "quote_currency": quote_currency,
        "task": "Classify this Forex news headline as BULLISH/BEARISH/NEUTRAL for "
        f"{base_currency}/{quote_currency}. Assess impact level (high/medium/low). "
        "Determine if it should BLOCK new entries (only block if high impact AND "
        "clearly directional against the pair). Return JSON with: direction, impact, "
        "confidence (0-100), reasoning, should_block (bool).",
    }
    try:
        advisory = reviewer.review(setup, purpose="news_interpretation")
    except Exception:
        return None

    if not advisory.available or not advisory.summary:
        return None

    # Parse the LLM's JSON response if it's embedded, otherwise derive from summary
    try:
        import re

        json_match = re.search(r"\{.*\}", advisory.summary, re.DOTALL)
        if json_match:
            data = json.loads(json_match.group())
            direction = str(data.get("direction", "NEUTRAL")).upper()
            impact = str(data.get("impact", "low")).lower()
            confidence = int(data.get("confidence", 50))
            should_block = bool(data.get("should_block", False))
            reasoning = str(data.get("reasoning", advisory.summary))
        else:
            direction = "NEUTRAL"
            impact = "low"
            confidence = 50
            should_block = False
            reasoning = advisory.summary
    except (json.JSONDecodeError, ValueError, KeyError, TypeError):
        direction = "NEUTRAL"
        impact = "low"
        confidence = 50
        should_block = False
        reasoning = advisory.summary

    return NewsInterpretation(
        headline=headline[:200],
        symbol=symbol,
        direction=direction,
        impact=impact,
        confidence=max(0, min(100, confidence)),
        reasoning=reasoning[:300],
        should_block=should_block,
    )


def blocking_interpretations(
    interpretations: Sequence[NewsInterpretation],
    *,
    min_confidence: int = 60,
) -> tuple[NewsInterpretation, ...]:
    """Filter interpretations that should block entries."""
    return tuple(
        i
        for i in interpretations
        if i.should_block and i.confidence >= min_confidence
    )
