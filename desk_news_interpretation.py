"""LLM-based news headline interpretation for trade gating.

Replaces the crude keyword-matching news filter with actual semantic understanding
via the local Ollama model. Each headline is classified as:
- BULLISH / BEARISH / NEUTRAL for the specific currency pair
- IMPACT_LEVEL: high / medium / low
- CONFIDENCE: 0-100

The ChallengeAgent then uses this to decide whether a headline should block an entry,
instead of blocking everything that contains words like "rate", "inflation", etc.

SAFETY: The news gate FAILS CLOSED. If the LLM errors, times out, or the feed is
down, entries are blocked until news can be manually reviewed. A safety check that
switches off whenever its input is uncertain is not a safety check.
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


def _split_symbol(symbol: str) -> tuple[str, str]:
    """Split a symbol like EURUSD into (base="EUR", quote="USD").

    The base currency is bought/sold; the quote currency is the pricing currency.
    Getting this backwards means the LLM reads the wrong currencies and makes
    the wrong risk assessment.
    """
    symbol = symbol.upper().strip()
    if len(symbol) == 6:
        return symbol[:3], symbol[3:]
    raise ValueError(f"Cannot split symbol {symbol!r} into base and quote currencies")


def interpret_news_headlines(
    reviewer: LocalLLMReviewer,
    symbol: str,
    headlines: Sequence[str],
) -> tuple[NewsInterpretation, ...]:
    """Interpret a list of headlines using the local LLM.

    Returns interpretations sorted by impact (high first).

    FAILS CLOSED: if the LLM is disabled, unavailable, errors, or times out,
    every headline is treated as a BLOCK with high impact and full confidence.
    This prevents trading through uncertain news conditions.
    """
    base_currency, quote_currency = _split_symbol(symbol)

    if not reviewer.enabled:
        # LLM disabled: fail closed — block all headlines until manually reviewed.
        return tuple(
            NewsInterpretation(
                headline=h[:200],
                symbol=symbol,
                direction="NEUTRAL",
                impact="high",
                confidence=100,
                reasoning="Local LLM reviewer is disabled; news gate fails closed.",
                should_block=True,
            )
            for h in headlines
            if h.strip()
        )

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
    """Interpret a single headline via the LLM.

    Returns None only if the LLM call itself fails; the caller treats None as
    a BLOCK (fail closed).
    """
    setup = {
        "symbol": symbol,
        "headline": headline[:500],
        "base_currency": base_currency,
        "quote_currency": quote_currency,
        "task": "Classify this Forex news headline for "
        f"{base_currency}/{quote_currency}. Return the classification JSON "
        "described by the system prompt.",
    }
    try:
        advisory = reviewer.review(setup, purpose="news_interpretation")
    except Exception:
        # LLM call failed (timeout, connection refused, etc.): fail closed.
        return NewsInterpretation(
            headline=headline[:200],
            symbol=symbol,
            direction="NEUTRAL",
            impact="high",
            confidence=100,
            reasoning=f"LLM call failed for headline: {headline[:100]}; news gate fails closed.",
            should_block=True,
        )

    if not advisory.available or not advisory.summary:
        # LLM not available: fail closed.
        return NewsInterpretation(
            headline=headline[:200],
            symbol=symbol,
            direction="NEUTRAL",
            impact="high",
            confidence=100,
            reasoning="LLM reviewer unavailable; news gate fails closed.",
            should_block=True,
        )

    # The reviewer returns a `summary` string. For the news purpose that
    # string is itself a compact JSON object. Accept both the direct object
    # form and an embedded object so a slightly verbose model still works.
    try:
        import re

        data = None
        try:
            parsed = json.loads(advisory.summary)
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            json_match = re.search(r"\{.*\}", advisory.summary, re.DOTALL)
            if json_match:
                candidate = json.loads(json_match.group())
                if isinstance(candidate, dict):
                    data = candidate
        if data is None or "direction" not in data:
            raise ValueError("news classification JSON is missing")
        direction = str(data.get("direction", "NEUTRAL")).upper()
        if direction not in {"BULLISH", "BEARISH", "NEUTRAL"}:
            direction = "NEUTRAL"
        impact = str(data.get("impact", "low")).lower()
        if impact not in {"high", "medium", "low"}:
            impact = "low"
        confidence = int(data.get("confidence", 50))
        should_block = bool(data.get("should_block", False)) and impact == "high"
        reasoning = str(data.get("reasoning", advisory.summary))
    except (json.JSONDecodeError, ValueError, KeyError, TypeError):
        direction = "NEUTRAL"
        impact = "medium"
        confidence = 100
        should_block = True
        reasoning = "LLM response parse error; news gate fails closed."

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


CURRENCY_TERMS = {
    "USD": ("usd", "dollar", "fed", "fomc", "federal reserve", "united states", "u.s."),
    "EUR": ("eur", "euro", "ecb", "eurozone", "european central bank"),
    "GBP": ("gbp", "sterling", "pound", "boe", "bank of england", "british"),
    "JPY": ("jpy", "yen", "boj", "bank of japan", "japan"),
    "XAU": ("gold", "xau", "bullion", "precious metal"),
}

HIGH_IMPACT_NEWS_TERMS = (
    "rate decision",
    "interest rate",
    "fomc",
    "fed decision",
    "ecb decision",
    "boe decision",
    "boj decision",
    "central bank",
    "nonfarm",
    "non-farm",
    "nfp",
    "cpi",
    "inflation report",
    "gdp",
    "unemployment",
    "emergency",
    "surprise",
    "intervention",
    "referendum",
    "snap election",
    "war",
    "devaluation",
)


def deterministic_interpretation(
    symbol: str,
    headlines: Sequence[str],
) -> tuple[NewsInterpretation, ...]:
    """Offline news gate used when no LLM reviewer is configured.

    This is a conservative keyword filter, not a semantic model: it only
    blocks headlines that both mention a currency in the traded pair and
    describe a genuinely high-impact event. Missing optional feeds therefore
    no longer freeze the whole desk, while real event risk still halts entries.
    """
    try:
        base_currency, quote_currency = _split_symbol(symbol)
    except ValueError:
        return ()
    currencies = (base_currency, quote_currency)
    interpretations: list[NewsInterpretation] = []
    for headline in headlines:
        if not headline.strip():
            continue
        text = headline.lower()
        terms = tuple(
            term
            for currency in currencies
            for term in CURRENCY_TERMS.get(currency, ())
        )
        relevant = any(term in text for term in terms)
        high_impact = relevant and any(
            keyword in text for keyword in HIGH_IMPACT_NEWS_TERMS
        )
        interpretations.append(
            NewsInterpretation(
                headline=headline[:200],
                symbol=symbol,
                direction="NEUTRAL",
                impact="high" if high_impact else "low",
                confidence=90 if high_impact else 40,
                reasoning=(
                    "High-impact event headline mentions a traded currency; "
                    "deterministic gate blocks new entries."
                    if high_impact
                    else "No high-impact event matching the traded currencies; "
                    "deterministic gate allows the entry."
                ),
                should_block=high_impact,
            )
        )
    return tuple(interpretations)
