"""Deterministic, offline news classification for trade-entry filtering."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class NewsInterpretation:
    """Deterministic classification of a headline for one currency pair."""

    headline: str
    symbol: str
    direction: str  # "BULLISH", "BEARISH", "NEUTRAL"
    impact: str  # "high", "medium", "low"
    confidence: int  # 0-100
    reasoning: str
    should_block: bool  # True if this headline should block entries


def _split_symbol(symbol: str) -> tuple[str, str]:
    """Split a symbol like EURUSD into its base and quote currencies."""
    symbol = symbol.upper().strip()
    if len(symbol) == 6:
        return symbol[:3], symbol[3:]
    raise ValueError(f"Cannot split symbol {symbol!r} into base and quote currencies")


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
    """Offline keyword gate for high-impact headlines affecting a traded pair.

    It blocks headlines that mention a currency in the pair and match a
    high-impact event term. Missing required feeds are handled by the caller.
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
