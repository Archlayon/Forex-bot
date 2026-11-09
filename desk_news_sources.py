"""Multi-source Forex news aggregation with pluggable adapters and sentiment analysis.

Each news source implements the ``NewsSource`` protocol and fails gracefully
(returning an empty list on any error). The ``NewsAggregator`` deduplicates
headlines across sources, and the ``SentimentAnalyzer`` classifies each article
using either the local LLM (batched, up to 5 headlines per call) or a
deterministic keyword fallback reusing the existing HIGH_IMPACT_NEWS_TERMS
pattern from ``desk_news_interpretation``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NewsArticle:
    source: str
    headline: str
    summary: str
    url: str
    published_at: str  # ISO 8601
    currencies_mentioned: tuple[str, ...]
    raw_category: str | None = None


@dataclass(frozen=True)
class SentimentResult:
    headline: str
    source: str
    sentiment: str  # "BULLISH", "BEARISH", "NEUTRAL"
    impact: str  # "high", "medium", "low"
    confidence: float  # 0-1
    reasoning: str
    should_block: bool


@dataclass(frozen=True)
class AggregatedNews:
    articles: tuple[NewsArticle, ...]
    sentiments: tuple[SentimentResult, ...]
    overall_sentiment: str  # "BULLISH", "BEARISH", "NEUTRAL"
    blocking_headlines: tuple[str, ...]
    summary: str


# ---------------------------------------------------------------------------
# Currency detection helpers
# ---------------------------------------------------------------------------

_CURRENCY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "USD": ("usd", "dollar", "fed", "fomc", "federal reserve", "united states", "u.s."),
    "EUR": ("eur", "euro", "ecb", "eurozone", "european central bank"),
    "GBP": ("gbp", "sterling", "pound", "boe", "bank of england", "british"),
    "JPY": ("jpy", "yen", "boj", "bank of japan", "japan"),
    "XAU": ("gold", "xau", "bullion", "precious metal"),
    "AUD": ("aud", "australian dollar", "rba", "reserve bank of australia"),
    "CAD": ("cad", "canadian dollar", "boc", "bank of canada"),
    "CHF": ("chf", "swiss franc", "snb", "swiss national bank"),
    "NZD": ("nzd", "new zealand dollar", "rbnz", "reserve bank of new zealand"),
}

# Reuse the existing high-impact keyword set from desk_news_interpretation.
try:
    from desk_news_interpretation import HIGH_IMPACT_NEWS_TERMS as _HIGH_IMPACT_TERMS
except ImportError:  # pragma: no cover - fallback if imported standalone
    _HIGH_IMPACT_TERMS = (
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

# Directional keyword hints for the deterministic fallback.
_BULLISH_TERMS = (
    "rally", "rallies", "rallied", "surge", "surges", "surged",
    "jump", "jumps", "jumped", "gain", "gains", "gained", "rise",
    "rises", "rose", "risen", "rising", "soar", "soars", "soared",
    "boost", "boosts", "higher", "strengthens", "strengthened",
    "upgrade", "upgrades", "beat", "beats", "surpass", "surpasses",
    "cut rates", "rate cut", "rate cuts", "easing", "stimulus",
    "rally",
)
_BEARISH_TERMS = (
    "plunge", "plunges", "plunged", "fall", "falls", "fell", "fallen",
    "falling", "drop", "drops", "dropped", "dropping", "decline",
    "declines", "declined", "slump", "slumps", "slumped", "crash",
    "crashes", "crashed", "loss", "losses", "lower", "weakens",
    "weakened", "downgrade", "downgrades", "miss", "misses",
    "hike rates", "rate hike", "rate hikes", "tightening",
    "selloff", "sell-off", "tumble", "tumbles", "tumbled", "tumbling",
)


def _detect_currencies(text: str) -> tuple[str, ...]:
    """Return tuple of ISO currency codes mentioned in *text*."""
    lower = text.lower()
    found: list[str] = []
    for code, keywords in _CURRENCY_KEYWORDS.items():
        if code.lower() in lower:
            found.append(code)
            continue
        if any(kw in lower for kw in keywords):
            found.append(code)
    return tuple(found)


# ---------------------------------------------------------------------------
# NewsSource protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class NewsSource(Protocol):
    """Protocol implemented by every pluggable news source adapter."""

    name: str

    def fetch(
        self, symbols: Sequence[str], *, timeout: float
    ) -> list[NewsArticle]:
        ...


# ---------------------------------------------------------------------------
# FinnhubNewsSource
# ---------------------------------------------------------------------------


class FinnhubNewsSource:
    """Thin adapter around the existing Finnhub forex news endpoint."""

    name = "Finnhub"

    _endpoint = "https://finnhub.io/api/v1/news"

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = (
            api_key
            or os.environ.get("FINNHUB_API_KEY", "")
            or os.environ.get("FINNHUB_TOKEN", "")
        ).strip()

    def fetch(
        self, symbols: Sequence[str], *, timeout: float
    ) -> list[NewsArticle]:
        if not self._api_key:
            logger.debug("Finnhub: no API key configured; skipping.")
            return []
        query = urllib.parse.urlencode(
            {"category": "forex", "token": self._api_key}
        )
        request = urllib.request.Request(
            f"{self._endpoint}?{query}",
            headers={"User-Agent": "ForexDesk/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status != 200:
                    logger.warning("Finnhub returned HTTP %s", response.status)
                    return []
                payload: Any = json.loads(response.read().decode("utf-8"))
        except (
            OSError,
            TimeoutError,
            urllib.error.URLError,
            urllib.error.HTTPError,
            json.JSONDecodeError,
        ) as exc:
            logger.warning("Finnhub fetch failed: %s", exc)
            return []
        if not isinstance(payload, list):
            return []

        articles: list[NewsArticle] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            headline = str(item.get("headline", "")).strip()
            if not headline:
                continue
            timestamp = item.get("datetime")
            published = ""
            if isinstance(timestamp, (int, float)):
                try:
                    published = datetime.fromtimestamp(
                        int(timestamp), tz=timezone.utc
                    ).isoformat()
                except (OSError, ValueError):
                    published = ""
            full_text = f"{headline} {item.get('summary', '')}"
            articles.append(
                NewsArticle(
                    source=str(item.get("source", "Finnhub")),
                    headline=headline,
                    summary=str(item.get("summary", ""))[:500],
                    url=str(item.get("url", "")),
                    published_at=published,
                    currencies_mentioned=_detect_currencies(full_text),
                    raw_category="forex",
                )
            )
        return articles


# ---------------------------------------------------------------------------
# RSSNewsSource
# ---------------------------------------------------------------------------

_DEFAULT_RSS_FEEDS: tuple[str, ...] = (
    "https://www.reuters.com/markets/currencies/rss",
    "https://www.bloomberg.com/markets/rss",
    "https://www.investing.com/rss/news_25.rss",  # Forex section
    "https://www.dailyfx.com/feeds/market-news",
)


class RSSNewsSource:
    """Fetches and parses RSS/Atom feeds using ``xml.etree.ElementTree``."""

    name = "RSS"

    def __init__(self, feed_urls: Sequence[str] | None = None) -> None:
        if feed_urls is None:
            env_feeds = os.environ.get("FOREX_RSS_FEEDS", "").strip()
            if env_feeds:
                feed_urls = tuple(
                    url.strip() for url in env_feeds.split(",") if url.strip()
                )
            else:
                feed_urls = _DEFAULT_RSS_FEEDS
        self._feed_urls = tuple(feed_urls)

    # -- public API --

    def fetch(
        self, symbols: Sequence[str], *, timeout: float
    ) -> list[NewsArticle]:
        articles: list[NewsArticle] = []
        for url in self._feed_urls:
            articles.extend(self._fetch_single(url, timeout=timeout))
        return articles

    # -- internals --

    @staticmethod
    def _strip_namespace(tag: str) -> str:
        """Remove XML namespace prefix from a tag like ``{http://...}title``."""
        if tag.startswith("{"):
            return tag.split("}", 1)[1]
        return tag

    @staticmethod
    def _parse_date(date_str: str) -> str:
        """Best-effort parse of common RSS/Atom date formats → ISO 8601."""
        if not date_str.strip():
            return ""
        date_str = date_str.strip()
        # RFC 822 / RFC 1123 (RSS 2.0): "Wed, 15 Jun 2026 14:30:00 GMT"
        for fmt in (
            "%a, %d %b %Y %H:%M:%S %Z",
            "%a, %d %b %Y %H:%M:%S %z",
            "%d %b %Y %H:%M:%S %Z",
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%SZ",
            "%Y-%m-%dT%H:%M:%S",
        ):
            try:
                parsed = datetime.strptime(date_str, fmt)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.isoformat()
            except ValueError:
                continue
        # Try fromisoformat as a last resort.
        try:
            parsed = datetime.fromisoformat(
                date_str.replace("Z", "+00:00")
            )
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.isoformat()
        except ValueError:
            return date_str  # Return raw string if we cannot parse.

    def _fetch_single(
        self, feed_url: str, *, timeout: float
    ) -> list[NewsArticle]:
        request = urllib.request.Request(
            feed_url,
            headers={
                "User-Agent": "ForexDesk/1.0 (RSS News Aggregator)",
                "Accept": "application/rss+xml, application/xml, text/xml",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status != 200:
                    logger.warning(
                        "RSS feed %s returned HTTP %s", feed_url, response.status
                    )
                    return []
                raw = response.read()
        except (
            OSError,
            TimeoutError,
            urllib.error.URLError,
            urllib.error.HTTPError,
        ) as exc:
            logger.warning("RSS fetch failed for %s: %s", feed_url, exc)
            return []

        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            logger.warning("RSS parse failed for %s: %s", feed_url, exc)
            return []

        source_name = self._extract_source_name(root, feed_url)
        items = self._extract_items(root)
        articles: list[NewsArticle] = []
        for item in items:
            headline = item.get("title", "").strip()
            if not headline:
                continue
            summary = item.get("description", "").strip()[:500]
            link = item.get("link", "").strip()
            published = self._parse_date(item.get("pub_date", ""))
            full_text = f"{headline} {summary}"
            articles.append(
                NewsArticle(
                    source=source_name,
                    headline=headline,
                    summary=summary,
                    url=link,
                    published_at=published,
                    currencies_mentioned=_detect_currencies(full_text),
                    raw_category=item.get("category"),
                )
            )
        return articles

    @staticmethod
    def _extract_source_name(root: ET.Element, feed_url: str) -> str:
        """Try to extract a human-readable feed title; fall back to URL host."""
        root_tag = RSSNewsSource._strip_namespace(root.tag)
        channel = None
        if root_tag == "rss":
            channel = root.find("channel")
        elif root_tag == "feed":
            channel = root  # Atom: feed IS the channel.

        if channel is not None:
            for child in channel:
                child_tag = RSSNewsSource._strip_namespace(child.tag)
                if child_tag in ("title",):
                    text = (child.text or "").strip()
                    if text:
                        return text

        # Fallback to hostname.
        try:
            parsed = urllib.parse.urlsplit(feed_url)
            return parsed.hostname or feed_url
        except ValueError:
            return feed_url

    @staticmethod
    def _extract_items(root: ET.Element) -> list[dict[str, str]]:
        """Extract items from either RSS 2.0 or Atom 1.0 feeds."""
        root_tag = RSSNewsSource._strip_namespace(root.tag)
        items: list[dict[str, str]] = []

        if root_tag == "rss":
            channel = root.find("channel")
            if channel is None:
                return []
            for elem in channel.findall("item"):
                items.append(RSSNewsSource._parse_rss_item(elem))
        elif root_tag == "feed":
            for elem in root:
                if RSSNewsSource._strip_namespace(elem.tag) == "entry":
                    items.append(RSSNewsSource._parse_atom_entry(elem))
        else:
            # Try to find item/entry elements at any level.
            for elem in root.iter():
                tag = RSSNewsSource._strip_namespace(elem.tag)
                if tag == "item":
                    items.append(RSSNewsSource._parse_rss_item(elem))
                elif tag == "entry":
                    items.append(RSSNewsSource._parse_atom_entry(elem))

        return items

    @staticmethod
    def _parse_rss_item(elem: ET.Element) -> dict[str, str]:
        result: dict[str, str] = {}
        for child in elem:
            tag = RSSNewsSource._strip_namespace(child.tag)
            if tag in ("title", "description", "link", "category"):
                if tag == "link" and not child.text:
                    # <link>URL</link> vs attribute form
                    result["link"] = child.text or ""
                else:
                    result[tag if tag != "description" else "description"] = (
                        child.text or ""
                    ).strip()
            elif tag == "pubDate":
                result["pub_date"] = (child.text or "").strip()
            elif tag == "guid":
                if "link" not in result or not result.get("link"):
                    result["link"] = (child.text or "").strip()
        return result

    @staticmethod
    def _parse_atom_entry(elem: ET.Element) -> dict[str, str]:
        result: dict[str, str] = {}
        for child in elem:
            tag = RSSNewsSource._strip_namespace(child.tag)
            if tag == "title":
                result["title"] = (child.text or "").strip()
            elif tag == "summary" or tag == "content":
                result["description"] = (child.text or "").strip()
            elif tag == "link":
                href = child.attrib.get("href", "")
                if href:
                    if "link" not in result:
                        result["link"] = href
                elif child.text:
                    result["link"] = child.text.strip()
            elif tag == "published" or tag == "updated":
                if "pub_date" not in result:
                    result["pub_date"] = (child.text or "").strip()
            elif tag == "category":
                if "category" not in result:
                    result["category"] = (child.text or child.attrib.get("term", "")).strip()
        return result


# ---------------------------------------------------------------------------
# CentralBankSource
# ---------------------------------------------------------------------------

# Approximate 2026 central bank meeting dates.
# These are hardcoded recurring patterns: 8 FOMC, 8 ECB, 8 BOE, 8 BOJ per year.
# Times are approximate decision announcement times in UTC.
_CENTRAL_BANK_DATES_2026: tuple[tuple[str, int, int, int, int, str], ...] = (
    # (bank, month, day, hour_utc, minute_utc, label)
    # FOMC — 8 scheduled meetings in 2026 (Wednesdays, approximate)
    ("FOMC", 1, 28, 19, 0, "FOMC Rate Decision"),
    ("FOMC", 3, 18, 18, 0, "FOMC Rate Decision"),
    ("FOMC", 4, 29, 18, 0, "FOMC Rate Decision"),
    ("FOMC", 6, 17, 18, 0, "FOMC Rate Decision"),
    ("FOMC", 7, 29, 18, 0, "FOMC Rate Decision"),
    ("FOMC", 9, 16, 18, 0, "FOMC Rate Decision"),
    ("FOMC", 10, 28, 18, 0, "FOMC Rate Decision"),
    ("FOMC", 12, 16, 19, 0, "FOMC Rate Decision"),
    # ECB — 8 Governing Council monetary policy meetings in 2026 (Thursdays)
    ("ECB", 1, 22, 13, 15, "ECB Rate Decision"),
    ("ECB", 3, 12, 13, 15, "ECB Rate Decision"),
    ("ECB", 4, 16, 13, 15, "ECB Rate Decision"),
    ("ECB", 6, 4, 13, 15, "ECB Rate Decision"),
    ("ECB", 7, 23, 13, 15, "ECB Rate Decision"),
    ("ECB", 9, 10, 13, 15, "ECB Rate Decision"),
    ("ECB", 10, 15, 13, 15, "ECB Rate Decision"),
    ("ECB", 12, 10, 13, 15, "ECB Rate Decision"),
    # BOE — 8 Monetary Policy Committee meetings in 2026 (Thursdays)
    ("BOE", 2, 5, 12, 0, "BOE Rate Decision"),
    ("BOE", 3, 19, 12, 0, "BOE Rate Decision"),
    ("BOE", 5, 14, 12, 0, "BOE Rate Decision"),
    ("BOE", 6, 18, 12, 0, "BOE Rate Decision"),
    ("BOE", 8, 6, 12, 0, "BOE Rate Decision"),
    ("BOE", 9, 17, 12, 0, "BOE Rate Decision"),
    ("BOE", 11, 5, 12, 0, "BOE Rate Decision"),
    ("BOE", 12, 17, 12, 0, "BOE Rate Decision"),
    # BOJ — 8 Monetary Policy Meetings in 2026 (variable, approximate)
    ("BOJ", 1, 20, 3, 0, "BOJ Rate Decision"),
    ("BOJ", 3, 17, 3, 0, "BOJ Rate Decision"),
    ("BOJ", 4, 30, 3, 0, "BOJ Rate Decision"),
    ("BOJ", 6, 17, 3, 0, "BOJ Rate Decision"),
    ("BOJ", 7, 31, 3, 0, "BOJ Rate Decision"),
    ("BOJ", 9, 22, 3, 0, "BOJ Rate Decision"),
    ("BOJ", 10, 30, 3, 0, "BOJ Rate Decision"),
    ("BOJ", 12, 19, 3, 0, "BOJ Rate Decision"),
)

_BANK_CURRENCIES: dict[str, tuple[str, ...]] = {
    "FOMC": ("USD",),
    "ECB": ("EUR",),
    "BOE": ("GBP",),
    "BOJ": ("JPY",),
}


class CentralBankSource:
    """Local static calendar of central bank meeting dates for the current year.

    No network calls: it generates articles for any central bank event
    within the next 24 hours. Each event becomes a synthetic ``NewsArticle``
    so it flows through the same sentiment pipeline as real headlines.
    """

    name = "CentralBank"

    def __init__(
        self,
        dates: Sequence[tuple[str, int, int, int, int, str]] | None = None,
    ) -> None:
        self._dates = tuple(dates) if dates is not None else _CENTRAL_BANK_DATES_2026

    def fetch(
        self, symbols: Sequence[str], *, timeout: float
    ) -> list[NewsArticle]:
        now = datetime.now(timezone.utc)
        articles: list[NewsArticle] = []
        symbol_currencies: set[str] = set()
        for sym in symbols:
            sym_upper = sym.upper().strip()
            if len(sym_upper) == 6:
                symbol_currencies.update((sym_upper[:3], sym_upper[3:]))

        for bank, month, day, hour, minute, label in self._dates:
            try:
                event_dt = datetime(
                    2026, month, day, hour, minute, tzinfo=timezone.utc
                )
            except ValueError:
                continue

            delta = event_dt - now
            # Flag events within 24 hours (imminent or just passed).
            if not (-timedelta(hours=1) <= delta <= timedelta(hours=24)):
                continue

            currencies = _BANK_CURRENCIES.get(bank, ())
            # If specific symbols are requested, only include events for
            # their currencies. If no symbols are given, include all.
            if symbol_currencies and not any(
                c in symbol_currencies for c in currencies
            ):
                continue

            published = event_dt.isoformat()
            headline = f"{label}: {bank} meeting on {event_dt.strftime('%Y-%m-%d %H:%M UTC')}"
            summary = (
                f"Upcoming {bank} monetary policy decision scheduled for "
                f"{event_dt.strftime('%B %d, %Y at %H:%M UTC')}. "
                f"Time until event: {delta}."
            )
            articles.append(
                NewsArticle(
                    source=f"CentralBankCalendar/{bank}",
                    headline=headline,
                    summary=summary,
                    url="",
                    published_at=published,
                    currencies_mentioned=currencies,
                    raw_category="central_bank",
                )
            )
        return articles


# ---------------------------------------------------------------------------
# NewsAggregator
# ---------------------------------------------------------------------------


class NewsAggregator:
    """Aggregates news from multiple sources with deduplication."""

    _MAX_ARTICLES = 30
    _DEDUP_PREFIX_LEN = 80

    def __init__(
        self,
        sources: Sequence[NewsSource] | None = None,
        *,
        llm_reviewer: Any | None = None,
        timeout: float = 10,
    ) -> None:
        if sources is None:
            sources = self._default_sources()
        self._sources = tuple(sources)
        self._llm_reviewer = llm_reviewer
        self._timeout = timeout
        self._sentiment_analyzer = SentimentAnalyzer(llm_reviewer=llm_reviewer)

    @staticmethod
    def _default_sources() -> tuple[NewsSource, ...]:
        """Build the default source set. All are optional and fail gracefully."""
        srcs: list[NewsSource] = []
        finnhub = FinnhubNewsSource()
        if finnhub._api_key:
            srcs.append(finnhub)
        srcs.append(RSSNewsSource())
        srcs.append(CentralBankSource())
        return tuple(srcs)

    def fetch_all(self, symbols: Sequence[str]) -> AggregatedNews:
        """Fetch and deduplicate articles from all configured sources."""
        all_articles: list[NewsArticle] = []
        source_errors: list[str] = []

        for source in self._sources:
            try:
                articles = source.fetch(symbols, timeout=self._timeout)
                all_articles.extend(articles)
            except Exception as exc:
                source_errors.append(f"{source.name}: {exc}")
                logger.warning(
                    "News source %s raised: %s", source.name, exc
                )

        if not all_articles:
            if source_errors:
                summary = (
                    f"All news sources failed ({len(source_errors)} error(s)); "
                    + "; ".join(source_errors[:3])
                )
            else:
                summary = "All news sources unavailable."
            return AggregatedNews(
                articles=(),
                sentiments=(),
                overall_sentiment="NEUTRAL",
                blocking_headlines=(),
                summary=summary,
            )

        deduped = self._deduplicate(all_articles)
        limited = deduped[: self._MAX_ARTICLES]

        sentiments = self._sentiment_analyzer.analyze(limited)
        overall, blocking_headlines = aggregate_sentiment(sentiments)

        summary_parts = [
            f"Aggregated {len(limited)} article(s) from "
            f"{len(self._sources)} source(s).",
            f"Overall sentiment: {overall}.",
        ]
        if blocking_headlines:
            summary_parts.append(
                f"{len(blocking_headlines)} blocking headline(s)."
            )
        if source_errors:
            summary_parts.append(
                f"{len(source_errors)} source(s) had errors."
            )
        summary = " ".join(summary_parts)

        return AggregatedNews(
            articles=tuple(limited),
            sentiments=sentiments,
            overall_sentiment=overall,
            blocking_headlines=tuple(h for h, _ in blocking_headlines),
            summary=summary,
        )

    def _deduplicate(
        self, articles: list[NewsArticle]
    ) -> list[NewsArticle]:
        """Deduplicate by case-insensitive headline similarity (first 80 chars)."""
        seen: set[str] = set()
        unique: list[NewsArticle] = []
        for article in articles:
            key = article.headline.lower().strip()[: self._DEDUP_PREFIX_LEN]
            if not key or key in seen:
                continue
            seen.add(key)
            unique.append(article)
        return unique


# ---------------------------------------------------------------------------
# SentimentAnalyzer
# ---------------------------------------------------------------------------


class SentimentAnalyzer:
    """Classifies news headlines using LLM (batched) or deterministic fallback."""

    _BATCH_SIZE = 5
    _VALID_SENTIMENTS = frozenset({"BULLISH", "BEARISH", "NEUTRAL"})
    _VALID_IMPACTS = frozenset({"high", "medium", "low"})

    def __init__(self, llm_reviewer: Any | None = None) -> None:
        self._llm_reviewer = llm_reviewer

    def analyze(
        self, articles: Sequence[NewsArticle]
    ) -> tuple[SentimentResult, ...]:
        if not articles:
            return ()

        # Check if LLM is available and enabled.
        if self._llm_reviewer is not None and getattr(
            self._llm_reviewer, "enabled", False
        ):
            return self._analyze_with_llm(articles)
        return tuple(self._analyze_deterministic(articles))

    # -- LLM path --

    def _analyze_with_llm(
        self, articles: Sequence[NewsArticle]
    ) -> tuple[SentimentResult, ...]:
        results: list[SentimentResult] = []
        for batch in self._batches(articles, self._BATCH_SIZE):
            batch_results = self._classify_batch(batch)
            results.extend(batch_results)
        return tuple(results)

    def _batches(
        self, articles: Sequence[NewsArticle], size: int
    ) -> list[list[NewsArticle]]:
        return [list(articles[i : i + size]) for i in range(0, len(articles), size)]

    def _classify_batch(
        self, batch: list[NewsArticle]
    ) -> list[SentimentResult]:
        """Send up to 5 headlines in one LLM call."""
        if not batch:
            return []

        # Build a combined prompt for batch classification.
        headlines_json = json.dumps(
            [
                {"index": i, "headline": a.headline[:200], "source": a.source}
                for i, a in enumerate(batch)
            ],
            ensure_ascii=False,
        )
        setup = {
            "symbol": "ALL",
            "headline": headlines_json,
            "base_currency": "ALL",
            "quote_currency": "ALL",
            "task": (
                "Classify each of the following Forex news headlines. "
                "Return a JSON array where each element has: "
                '"index" (integer matching input), "direction" '
                '("BULLISH"/"BEARISH"/"NEUTRAL"), "impact" '
                '("high"/"medium"/"low"), "confidence" (0-100), '
                '"should_block" (boolean), and "reasoning" (brief string). '
                "Set should_block to true ONLY when impact is high AND the "
                "headline is clearly directional against fresh entries."
            ),
        }

        try:
            advisory = self._llm_reviewer.review(
                setup, purpose="news_interpretation"
            )
        except Exception as exc:
            logger.warning(
                "LLM batch classification failed: %s; falling back", exc
            )
            return self._analyze_deterministic(batch)

        if not advisory.available or not advisory.summary:
            return self._analyze_deterministic(batch)

        # Parse the batch response. The summary field should contain a JSON
        # array (or an object with an array) of classifications.
        parsed = self._parse_batch_response(advisory.summary)
        if parsed is None:
            return self._analyze_deterministic(batch)

        results: list[SentimentResult] = []
        index_map: dict[int, NewsArticle] = {
            i: article for i, article in enumerate(batch)
        }
        for item in parsed:
            idx = item.get("index")
            if not isinstance(idx, int) or idx not in index_map:
                continue
            article = index_map[idx]
            results.append(self._build_result_from_llm(article, item))

        # If the LLM didn't return all items, fill the gaps deterministically.
        if len(results) < len(batch):
            covered_indices = {
                item.get("index")
                for item in parsed
                if isinstance(item.get("index"), int)
            }
            for i, article in enumerate(batch):
                if i not in covered_indices:
                    results.append(self._deterministic_single(article))

        return results

    @staticmethod
    def _parse_batch_response(summary: str) -> list[dict] | None:
        """Parse the LLM batch response into a list of classification dicts."""
        # Try direct JSON parse first.
        try:
            parsed = json.loads(summary)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
            if isinstance(parsed, dict) and "results" in parsed:
                if isinstance(parsed["results"], list):
                    return [
                        item
                        for item in parsed["results"]
                        if isinstance(item, dict)
                    ]
        except json.JSONDecodeError:
            pass

        # Try to extract a JSON array from the text.
        match = re.search(r"\[.*\]", summary, re.DOTALL)
        if match:
            try:
                candidate = json.loads(match.group())
                if isinstance(candidate, list):
                    return [item for item in candidate if isinstance(item, dict)]
            except json.JSONDecodeError:
                pass

        # Try to extract a JSON object with a "results" key.
        match = re.search(r"\{.*\}", summary, re.DOTALL)
        if match:
            try:
                candidate = json.loads(match.group())
                if isinstance(candidate, dict) and "results" in candidate:
                    if isinstance(candidate["results"], list):
                        return [
                            item
                            for item in candidate["results"]
                            if isinstance(item, dict)
                        ]
            except json.JSONDecodeError:
                pass

        return None

    def _build_result_from_llm(
        self, article: NewsArticle, data: dict
    ) -> SentimentResult:
        direction = str(data.get("direction", "NEUTRAL")).upper()
        if direction not in self._VALID_SENTIMENTS:
            direction = "NEUTRAL"

        impact = str(data.get("impact", "low")).lower()
        if impact not in self._VALID_IMPACTS:
            impact = "low"

        confidence_raw = data.get("confidence", 50)
        try:
            confidence_val = float(confidence_raw)
        except (TypeError, ValueError):
            confidence_val = 50.0
        confidence = max(0.0, min(1.0, confidence_val / 100.0))

        should_block = bool(data.get("should_block", False)) and impact == "high"
        reasoning = str(data.get("reasoning", ""))[:300]

        return SentimentResult(
            headline=article.headline[:200],
            source=article.source,
            sentiment=direction,
            impact=impact,
            confidence=confidence,
            reasoning=reasoning,
            should_block=should_block,
        )

    # -- Deterministic fallback --

    def _analyze_deterministic(
        self, articles: Sequence[NewsArticle]
    ) -> list[SentimentResult]:
        return [self._deterministic_single(a) for a in articles]

    @staticmethod
    def _deterministic_single(article: NewsArticle) -> SentimentResult:
        """Keyword-based classification reusing HIGH_IMPACT_NEWS_TERMS."""
        text = article.headline.lower()
        full_text = f"{article.headline} {article.summary}".lower()

        high_impact = any(kw in text or kw in full_text for kw in _HIGH_IMPACT_TERMS)

        # Directional hint from bullish/bearish keywords using word boundaries
        # to avoid false matches (e.g. "rise" inside "surprise").
        bullish = any(
            re.search(rf"\b{re.escape(kw)}\b", text) for kw in _BULLISH_TERMS
        )
        bearish = any(
            re.search(rf"\b{re.escape(kw)}\b", text) for kw in _BEARISH_TERMS
        )

        if bullish and not bearish:
            sentiment = "BULLISH"
        elif bearish and not bullish:
            sentiment = "BEARISH"
        else:
            sentiment = "NEUTRAL"

        impact = "high" if high_impact else "low"
        confidence = 0.9 if high_impact else 0.4
        should_block = high_impact
        reasoning = (
            "High-impact keyword match; deterministic gate blocks entries."
            if high_impact
            else "No high-impact keyword match; deterministic gate allows entries."
        )

        return SentimentResult(
            headline=article.headline[:200],
            source=article.source,
            sentiment=sentiment,
            impact=impact,
            confidence=confidence,
            reasoning=reasoning,
            should_block=should_block,
        )


# ---------------------------------------------------------------------------
# aggregate_sentiment
# ---------------------------------------------------------------------------

_IMPACT_WEIGHTS: dict[str, float] = {
    "high": 3.0,
    "medium": 2.0,
    "low": 1.0,
}


def aggregate_sentiment(
    sentiments: Sequence[SentimentResult],
) -> tuple[str, tuple[str, str]]:
    """Aggregate individual sentiment results into an overall direction.

    Returns ``(overall_sentiment, blocking_headlines)`` where
    ``blocking_headlines`` is a tuple of ``(headline, source)`` pairs.

    Overall is weighted by ``confidence * impact_weight``. A blocking
    headline is any ``SentimentResult`` with ``should_block=True``.
    """
    if not sentiments:
        return "NEUTRAL", ()

    bullish_score = 0.0
    bearish_score = 0.0
    blocking: list[tuple[str, str]] = []

    for s in sentiments:
        weight = s.confidence * _IMPACT_WEIGHTS.get(s.impact, 1.0)
        if s.sentiment == "BULLISH":
            bullish_score += weight
        elif s.sentiment == "BEARISH":
            bearish_score += weight
        if s.should_block:
            blocking.append((s.headline, s.source))

    if bullish_score > bearish_score and bullish_score > 0:
        overall = "BULLISH"
    elif bearish_score > bullish_score and bearish_score > 0:
        overall = "BEARISH"
    else:
        overall = "NEUTRAL"

    return overall, tuple(blocking)
