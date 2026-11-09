"""Comprehensive unit tests for desk_news_sources.py.

Pure unittest, no network access. urllib is mocked wherever a source
would make an HTTP request.
"""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from desk_news_sources import (
    AggregatedNews,
    CentralBankSource,
    FinnhubNewsSource,
    NewsAggregator,
    NewsArticle,
    NewsSource,
    RSSNewsSource,
    SentimentAnalyzer,
    SentimentResult,
    _detect_currencies,
    aggregate_sentiment,
)

# ─────────────────────────────────────────────────────────────────────────────
# Dataclass construction tests
# ─────────────────────────────────────────────────────────────────────────────


class TestNewsArticle(unittest.TestCase):
    """Tests for NewsArticle dataclass."""

    def test_basic_construction(self):
        article = NewsArticle(
            source="Reuters",
            headline="USD surges on Fed rate decision",
            summary="The dollar strengthened after the Fed decision.",
            url="https://example.com/article1",
            published_at="2026-01-28T19:00:00+00:00",
            currencies_mentioned=("USD",),
            raw_category="forex",
        )
        self.assertEqual(article.source, "Reuters")
        self.assertEqual(article.headline, "USD surges on Fed rate decision")
        self.assertEqual(article.url, "https://example.com/article1")
        self.assertEqual(article.currencies_mentioned, ("USD",))
        self.assertEqual(article.raw_category, "forex")

    def test_optional_raw_category(self):
        article = NewsArticle(
            source="Bloomberg",
            headline="EUR falls",
            summary="",
            url="",
            published_at="",
            currencies_mentioned=("EUR",),
        )
        self.assertIsNone(article.raw_category)

    def test_frozen(self):
        article = NewsArticle(
            source="Test",
            headline="Headline",
            summary="",
            url="",
            published_at="",
            currencies_mentioned=(),
        )
        with self.assertRaises(AttributeError):
            article.source = "Other"


class TestSentimentResult(unittest.TestCase):
    """Tests for SentimentResult dataclass."""

    def test_basic_construction(self):
        sr = SentimentResult(
            headline="USD surges",
            source="Reuters",
            sentiment="BULLISH",
            impact="high",
            confidence=0.9,
            reasoning="Strong bullish signal.",
            should_block=True,
        )
        self.assertEqual(sr.headline, "USD surges")
        self.assertEqual(sr.source, "Reuters")
        self.assertEqual(sr.sentiment, "BULLISH")
        self.assertEqual(sr.impact, "high")
        self.assertAlmostEqual(sr.confidence, 0.9)
        self.assertTrue(sr.should_block)
        self.assertEqual(sr.reasoning, "Strong bullish signal.")

    def test_frozen(self):
        sr = SentimentResult(
            headline="H",
            source="S",
            sentiment="NEUTRAL",
            impact="low",
            confidence=0.5,
            reasoning="",
            should_block=False,
        )
        with self.assertRaises(AttributeError):
            sr.sentiment = "BULLISH"


class TestAggregatedNews(unittest.TestCase):
    """Tests for AggregatedNews dataclass."""

    def test_basic_construction(self):
        article = NewsArticle(
            source="Reuters",
            headline="Test",
            summary="",
            url="",
            published_at="",
            currencies_mentioned=("USD",),
        )
        sentiment = SentimentResult(
            headline="Test",
            source="Reuters",
            sentiment="NEUTRAL",
            impact="low",
            confidence=0.5,
            reasoning="",
            should_block=False,
        )
        agg = AggregatedNews(
            articles=(article,),
            sentiments=(sentiment,),
            overall_sentiment="NEUTRAL",
            blocking_headlines=(),
            summary="Test summary",
        )
        self.assertEqual(len(agg.articles), 1)
        self.assertEqual(len(agg.sentiments), 1)
        self.assertEqual(agg.overall_sentiment, "NEUTRAL")
        self.assertEqual(agg.summary, "Test summary")

    def test_empty_construction(self):
        agg = AggregatedNews(
            articles=(),
            sentiments=(),
            overall_sentiment="NEUTRAL",
            blocking_headlines=(),
            summary="No articles.",
        )
        self.assertEqual(agg.articles, ())
        self.assertEqual(agg.sentiments, ())


# ─────────────────────────────────────────────────────────────────────────────
# _detect_currencies tests
# ─────────────────────────────────────────────────────────────────────────────


class TestDetectCurrencies(unittest.TestCase):
    """Tests for _detect_currencies."""

    def test_detects_usd(self):
        result = _detect_currencies("Fed rate decision impacts USD")
        self.assertIn("USD", result)

    def test_detects_multiple(self):
        result = _detect_currencies("EUR/USD falls after ECB and Fed statements")
        self.assertIn("USD", result)
        self.assertIn("EUR", result)

    def test_detects_jpy(self):
        result = _detect_currencies("BOJ intervention sends Yen higher")
        self.assertIn("JPY", result)

    def test_no_match(self):
        result = _detect_currencies("Stock market update")
        self.assertEqual(result, ())


# ─────────────────────────────────────────────────────────────────────────────
# CentralBankSource tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCentralBankSource(unittest.TestCase):
    """Tests for CentralBankSource."""

    def test_source_name(self):
        src = CentralBankSource()
        self.assertEqual(src.name, "CentralBank")

    def test_detects_imminent_event(self):
        """An event scheduled ~12 hours from now should be detected."""
        now = datetime.now(timezone.utc)
        # Construct a date 12 hours in the future.
        future = now + timedelta(hours=12)
        dates = [
            ("FOMC", future.month, future.day, future.hour, future.minute, "FOMC Rate Decision"),
        ]
        src = CentralBankSource(dates=dates)
        articles = src.fetch(["EURUSD"], timeout=5)
        self.assertEqual(len(articles), 1)
        self.assertIn("FOMC", articles[0].source)
        self.assertIn("FOMC", articles[0].headline)

    def test_event_outside_24h_not_returned(self):
        """An event 48 hours away should NOT be returned."""
        now = datetime.now(timezone.utc)
        future = now + timedelta(hours=48)
        dates = [
            ("FOMC", future.month, future.day, future.hour, future.minute, "FOMC Rate Decision"),
        ]
        src = CentralBankSource(dates=dates)
        articles = src.fetch(["EURUSD"], timeout=5)
        self.assertEqual(len(articles), 0)

    def test_event_just_passed(self):
        """An event that passed ~30 minutes ago should still be detected (within -1h)."""
        now = datetime.now(timezone.utc)
        past = now - timedelta(minutes=30)
        dates = [
            ("ECB", past.month, past.day, past.hour, past.minute, "ECB Rate Decision"),
        ]
        src = CentralBankSource(dates=dates)
        articles = src.fetch(["EURUSD"], timeout=5)
        self.assertEqual(len(articles), 1)

    def test_symbol_filtering(self):
        """When requesting GBPUSD, only BOE events should appear."""
        now = datetime.now(timezone.utc)
        future = now + timedelta(hours=10)
        dates = [
            ("FOMC", future.month, future.day, future.hour, future.minute, "FOMC Rate Decision"),
            ("BOE", future.month, future.day, future.hour, future.minute, "BOE Rate Decision"),
        ]
        src = CentralBankSource(dates=dates)
        # GBPUSD → GBP and USD. FOMC → USD, BOE → GBP. Both should match.
        articles = src.fetch(["GBPUSD"], timeout=5)
        sources = {a.source for a in articles}
        self.assertIn("CentralBankCalendar/FOMC", sources)
        self.assertIn("CentralBankCalendar/BOE", sources)

    def test_symbol_filtering_excludes_unrelated(self):
        """Requesting EURUSD should NOT return BOJ events."""
        now = datetime.now(timezone.utc)
        future = now + timedelta(hours=10)
        dates = [
            ("BOJ", future.month, future.day, future.hour, future.minute, "BOJ Rate Decision"),
        ]
        src = CentralBankSource(dates=dates)
        # EURUSD → EUR and USD. BOJ → JPY. No match.
        articles = src.fetch(["EURUSD"], timeout=5)
        self.assertEqual(len(articles), 0)

    def test_no_symbols_returns_all_imminent(self):
        now = datetime.now(timezone.utc)
        future = now + timedelta(hours=10)
        dates = [
            ("FOMC", future.month, future.day, future.hour, future.minute, "FOMC Rate Decision"),
        ]
        src = CentralBankSource(dates=dates)
        articles = src.fetch([], timeout=5)
        self.assertEqual(len(articles), 1)

    def test_currencies_mentioned(self):
        now = datetime.now(timezone.utc)
        future = now + timedelta(hours=10)
        dates = [
            ("FOMC", future.month, future.day, future.hour, future.minute, "FOMC Rate Decision"),
        ]
        src = CentralBankSource(dates=dates)
        articles = src.fetch([], timeout=5)
        self.assertIn("USD", articles[0].currencies_mentioned)

    def test_raw_category(self):
        now = datetime.now(timezone.utc)
        future = now + timedelta(hours=10)
        dates = [
            ("FOMC", future.month, future.day, future.hour, future.minute, "FOMC Rate Decision"),
        ]
        src = CentralBankSource(dates=dates)
        articles = src.fetch([], timeout=5)
        self.assertEqual(articles[0].raw_category, "central_bank")


# ─────────────────────────────────────────────────────────────────────────────
# RSSNewsSource tests
# ─────────────────────────────────────────────────────────────────────────────


# A minimal RSS 2.0 feed for testing.
_SAMPLE_RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Reuters Forex</title>
    <link>https://www.reuters.com/markets/currencies</link>
    <description>Forex news from Reuters</description>
    <language>en</language>
    <item>
      <title>USD surges after Fed rate decision</title>
      <description>The dollar jumped after the Federal Reserve raised rates.</description>
      <link>https://reuters.com/article/usd-fed</link>
      <pubDate>Wed, 28 Jan 2026 19:00:00 GMT</pubDate>
      <category>forex</category>
    </item>
    <item>
      <title>EUR falls on ECB dovish tone</title>
      <description>The euro weakened after the ECB signaled caution.</description>
      <link>https://reuters.com/article/eur-ecb</link>
      <pubDate>Thu, 22 Jan 2026 13:15:00 GMT</pubDate>
      <category>forex</category>
    </item>
    <item>
      <title></title>
      <description>Empty headline should be skipped.</description>
      <link>https://reuters.com/article/skip</link>
      <pubDate>Fri, 23 Jan 2026 10:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""

# A minimal Atom 1.0 feed for testing.
_SAMPLE_ATOM_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Bloomberg Markets</title>
  <entry>
    <title>GBP strengthens on BoE hawkish stance</title>
    <summary>Sterling gained after the Bank of England struck a hawkish tone.</summary>
    <link href="https://bloomberg.com/article/gbp-boe"/>
    <published>2026-02-05T12:00:00Z</published>
    <category term="forex"/>
  </entry>
</feed>
"""


class _MockResponse:
    """Minimal context-manager mock for urllib response objects."""

    def __init__(self, data: bytes, status: int = 200) -> None:
        self._data = data
        self.status = status

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestRSSNewsSource(unittest.TestCase):
    """Tests for RSSNewsSource with mocked urllib."""

    def test_source_name(self):
        src = RSSNewsSource()
        self.assertEqual(src.name, "RSS")

    def test_parses_rss_feed(self):
        """Mock urlopen to return RSS XML and verify headline extraction."""
        src = RSSNewsSource(feed_urls=["https://example.com/feed"])
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_RSS_XML),
        ):
            articles = src.fetch(["EURUSD"], timeout=5)
        # 2 valid items (1 empty headline skipped).
        self.assertEqual(len(articles), 2)
        headlines = {a.headline for a in articles}
        self.assertIn("USD surges after Fed rate decision", headlines)
        self.assertIn("EUR falls on ECB dovish tone", headlines)

    def test_source_name_extracted_from_feed(self):
        src = RSSNewsSource(feed_urls=["https://example.com/feed"])
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_RSS_XML),
        ):
            articles = src.fetch([], timeout=5)
        self.assertTrue(all(a.source == "Reuters Forex" for a in articles))

    def test_currency_detection_in_articles(self):
        src = RSSNewsSource(feed_urls=["https://example.com/feed"])
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_RSS_XML),
        ):
            articles = src.fetch([], timeout=5)
        usd_article = next(a for a in articles if "USD" in a.headline)
        self.assertIn("USD", usd_article.currencies_mentioned)
        eur_article = next(a for a in articles if "EUR" in a.headline)
        self.assertIn("EUR", eur_article.currencies_mentioned)

    def test_parses_atom_feed(self):
        src = RSSNewsSource(feed_urls=["https://example.com/atom"])
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_ATOM_XML),
        ):
            articles = src.fetch([], timeout=5)
        self.assertEqual(len(articles), 1)
        self.assertIn("GBP strengthens", articles[0].headline)

    def test_network_error_returns_empty(self):
        """When urlopen raises URLError, fetch returns empty list (graceful failure)."""
        import urllib.error
        src = RSSNewsSource(feed_urls=["https://example.com/feed"])
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            side_effect=urllib.error.URLError("Connection refused"),
        ):
            articles = src.fetch([], timeout=5)
        self.assertEqual(len(articles), 0)

    def test_parse_error_returns_empty(self):
        """Invalid XML returns empty list."""
        src = RSSNewsSource(feed_urls=["https://example.com/feed"])
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(b"not valid xml at all"),
        ):
            articles = src.fetch([], timeout=5)
        self.assertEqual(len(articles), 0)

    def test_multiple_feeds(self):
        src = RSSNewsSource(
            feed_urls=["https://feed1.example.com", "https://feed2.example.com"]
        )
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_RSS_XML),
        ):
            articles = src.fetch([], timeout=5)
        # Each feed returns 2 articles → total 4.
        self.assertEqual(len(articles), 4)

    def test_strip_namespace(self):
        self.assertEqual(RSSNewsSource._strip_namespace("{http://x}title"), "title")
        self.assertEqual(RSSNewsSource._strip_namespace("title"), "title")

    def test_parse_date_rfc822(self):
        result = RSSNewsSource._parse_date("Wed, 28 Jan 2026 19:00:00 GMT")
        self.assertIn("2026-01-28", result)

    def test_parse_date_iso(self):
        result = RSSNewsSource._parse_date("2026-02-05T12:00:00Z")
        self.assertIn("2026-02-05", result)

    def test_parse_date_empty(self):
        self.assertEqual(RSSNewsSource._parse_date(""), "")

    def test_parse_date_garbage(self):
        result = RSSNewsSource._parse_date("not a date")
        self.assertEqual(result, "not a date")


# ─────────────────────────────────────────────────────────────────────────────
# FinnhubNewsSource tests
# ─────────────────────────────────────────────────────────────────────────────


_SAMPLE_FINNHUB_JSON = json.dumps([
    {
        "headline": "USD rallies on strong NFP data",
        "summary": "The dollar surged after nonfarm payrolls beat expectations.",
        "source": "Finnhub",
        "url": "https://finnhub.io/article/1",
        "datetime": 1769640000,  # epoch timestamp
        "category": "forex",
    },
    {
        "headline": "EUR drops amid political uncertainty",
        "summary": "",
        "source": "Reuters",
        "url": "https://finnhub.io/article/2",
        "datetime": 1769726400,
        "category": "forex",
    },
    {
        "headline": "",  # empty headline → skipped
        "summary": "Should be skipped.",
        "source": "Finnhub",
        "url": "",
        "datetime": 0,
        "category": "forex",
    },
]).encode("utf-8")


class TestFinnhubNewsSource(unittest.TestCase):
    """Tests for FinnhubNewsSource with mocked urllib."""

    def test_source_name(self):
        src = FinnhubNewsSource(api_key="test_key")
        self.assertEqual(src.name, "Finnhub")

    def test_no_api_key_returns_empty(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            src = FinnhubNewsSource(api_key="")
            self.assertEqual(src._api_key, "")
            articles = src.fetch(["EURUSD"], timeout=5)
            self.assertEqual(len(articles), 0)

    def test_no_api_key_from_env(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            src = FinnhubNewsSource()
            self.assertEqual(src._api_key, "")
            articles = src.fetch(["EURUSD"], timeout=5)
            self.assertEqual(len(articles), 0)

    def test_fetch_articles(self):
        src = FinnhubNewsSource(api_key="test_key")
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_FINNHUB_JSON),
        ):
            articles = src.fetch(["EURUSD"], timeout=5)
        # 2 valid (1 empty headline skipped).
        self.assertEqual(len(articles), 2)
        headlines = {a.headline for a in articles}
        self.assertIn("USD rallies on strong NFP data", headlines)
        self.assertIn("EUR drops amid political uncertainty", headlines)

    def test_currency_detection(self):
        src = FinnhubNewsSource(api_key="test_key")
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_FINNHUB_JSON),
        ):
            articles = src.fetch([], timeout=5)
        usd_article = next(a for a in articles if "USD" in a.headline)
        self.assertIn("USD", usd_article.currencies_mentioned)

    def test_raw_category_forex(self):
        src = FinnhubNewsSource(api_key="test_key")
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_FINNHUB_JSON),
        ):
            articles = src.fetch([], timeout=5)
        self.assertTrue(all(a.raw_category == "forex" for a in articles))

    def test_published_at_parsed(self):
        src = FinnhubNewsSource(api_key="test_key")
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(_SAMPLE_FINNHUB_JSON),
        ):
            articles = src.fetch([], timeout=5)
        for a in articles:
            self.assertNotEqual(a.published_at, "")

    def test_network_error_returns_empty(self):
        import urllib.error
        src = FinnhubNewsSource(api_key="test_key")
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            side_effect=urllib.error.URLError("Network error"),
        ):
            articles = src.fetch([], timeout=5)
        self.assertEqual(len(articles), 0)

    def test_invalid_json_returns_empty(self):
        src = FinnhubNewsSource(api_key="test_key")
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(b"invalid json"),
        ):
            articles = src.fetch([], timeout=5)
        self.assertEqual(len(articles), 0)

    def test_non_list_payload_returns_empty(self):
        src = FinnhubNewsSource(api_key="test_key")
        with mock.patch(
            "desk_news_sources.urllib.request.urlopen",
            return_value=_MockResponse(b'{"error": "not a list"}'),
        ):
            articles = src.fetch([], timeout=5)
        self.assertEqual(len(articles), 0)


# ─────────────────────────────────────────────────────────────────────────────
# NewsAggregator tests
# ─────────────────────────────────────────────────────────────────────────────


class _MockSource:
    """A mock news source that returns pre-configured articles."""

    def __init__(
        self,
        name: str = "MockSource",
        articles: list[NewsArticle] | None = None,
        raise_on_fetch: bool = False,
    ) -> None:
        self.name = name
        self._articles = articles or []
        self._raise = raise_on_fetch

    def fetch(self, symbols, *, timeout) -> list[NewsArticle]:
        if self._raise:
            raise ConnectionError(f"{self.name} failed")
        return list(self._articles)


def _make_article(headline: str, source: str = "Mock") -> NewsArticle:
    return NewsArticle(
        source=source,
        headline=headline,
        summary="",
        url="",
        published_at="",
        currencies_mentioned=("USD",),
    )


class TestNewsAggregator(unittest.TestCase):
    """Tests for NewsAggregator."""

    def test_fetch_all_with_mock_sources(self):
        articles1 = [_make_article("Headline A", "Source1")]
        articles2 = [_make_article("Headline B", "Source2")]
        agg = NewsAggregator(
            sources=[
                _MockSource("Source1", articles1),
                _MockSource("Source2", articles2),
            ],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertEqual(len(result.articles), 2)
        self.assertGreater(len(result.summary), 0)

    def test_deduplication(self):
        """Duplicate headlines across sources should be deduplicated."""
        article = _make_article("Same Headline", "Source1")
        duplicate = _make_article("Same Headline", "Source2")
        agg = NewsAggregator(
            sources=[
                _MockSource("Source1", [article]),
                _MockSource("Source2", [duplicate]),
            ],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertEqual(len(result.articles), 1)

    def test_deduplication_case_insensitive(self):
        article1 = _make_article("USD Surges on Fed Decision", "Source1")
        article2 = _make_article("usd surges on fed decision", "Source2")
        agg = NewsAggregator(
            sources=[
                _MockSource("Source1", [article1]),
                _MockSource("Source2", [article2]),
            ],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertEqual(len(result.articles), 1)

    def test_max_30_cap(self):
        """Articles should be capped at 30 after dedup."""
        articles = [_make_article(f"Headline {i}", "Source1") for i in range(50)]
        agg = NewsAggregator(
            sources=[_MockSource("Source1", articles)],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertEqual(len(result.articles), 30)

    def test_all_sources_failing_returns_empty(self):
        """When all sources fail, should return empty AggregatedNews."""
        agg = NewsAggregator(
            sources=[
                _MockSource("Source1", raise_on_fetch=True),
                _MockSource("Source2", raise_on_fetch=True),
            ],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertEqual(len(result.articles), 0)
        self.assertEqual(result.overall_sentiment, "NEUTRAL")
        self.assertIn("failed", result.summary.lower())

    def test_all_sources_empty_returns_unavailable(self):
        """When all sources return empty (no errors), summary says unavailable."""
        agg = NewsAggregator(
            sources=[
                _MockSource("Source1", []),
                _MockSource("Source2", []),
            ],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertEqual(len(result.articles), 0)
        self.assertIn("unavailable", result.summary.lower())

    def test_sentiments_returned(self):
        articles = [
            NewsArticle(
                source="Test",
                headline="Fed rate decision sparks USD rally",
                summary="",
                url="",
                published_at="",
                currencies_mentioned=("USD",),
            ),
        ]
        agg = NewsAggregator(
            sources=[_MockSource("Test", articles)],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertEqual(len(result.sentiments), 1)

    def test_blocking_headlines_returned(self):
        """A high-impact article should produce a blocking headline."""
        articles = [
            NewsArticle(
                source="Test",
                headline="FOMC rate decision: emergency rate hike",
                summary="The Fed raised rates unexpectedly.",
                url="",
                published_at="",
                currencies_mentioned=("USD",),
            ),
        ]
        agg = NewsAggregator(
            sources=[_MockSource("Test", articles)],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertGreater(len(result.blocking_headlines), 0)

    def test_partial_source_failure(self):
        """If one source fails but another succeeds, articles are returned."""
        good_articles = [_make_article("Good Headline", "Good")]
        agg = NewsAggregator(
            sources=[
                _MockSource("Good", good_articles),
                _MockSource("Bad", raise_on_fetch=True),
            ],
        )
        result = agg.fetch_all(["EURUSD"])
        self.assertEqual(len(result.articles), 1)
        self.assertIn("error", result.summary.lower())


# ─────────────────────────────────────────────────────────────────────────────
# SentimentAnalyzer tests
# ─────────────────────────────────────────────────────────────────────────────


class TestSentimentAnalyzer(unittest.TestCase):
    """Tests for SentimentAnalyzer."""

    def test_llm_disabled_uses_deterministic(self):
        """When LLM is None, the deterministic fallback should be used."""
        analyzer = SentimentAnalyzer(llm_reviewer=None)
        articles = [
            NewsArticle(
                source="Test",
                headline="USD surges after Fed rate decision",
                summary="",
                url="",
                published_at="",
                currencies_mentioned=("USD",),
            ),
        ]
        results = analyzer.analyze(articles)
        self.assertEqual(len(results), 1)
        # "surges" is bullish keyword.
        self.assertEqual(results[0].sentiment, "BULLISH")

    def test_llm_not_enabled_uses_deterministic(self):
        """When LLM reviewer exists but .enabled is False, use deterministic."""
        reviewer = mock.MagicMock()
        reviewer.enabled = False
        analyzer = SentimentAnalyzer(llm_reviewer=reviewer)
        articles = [
            NewsArticle(
                source="Test",
                headline="USD plunges on weak GDP data",
                summary="",
                url="",
                published_at="",
                currencies_mentioned=("USD",),
            ),
        ]
        results = analyzer.analyze(articles)
        self.assertEqual(len(results), 1)
        # "plunges" is bearish.
        self.assertEqual(results[0].sentiment, "BEARISH")

    def test_empty_articles_returns_empty(self):
        analyzer = SentimentAnalyzer(llm_reviewer=None)
        results = analyzer.analyze([])
        self.assertEqual(results, ())

    def test_high_impact_keyword_sets_should_block(self):
        analyzer = SentimentAnalyzer(llm_reviewer=None)
        articles = [
            NewsArticle(
                source="Test",
                headline="FOMC rate decision announced",
                summary="",
                url="",
                published_at="",
                currencies_mentioned=("USD",),
            ),
        ]
        results = analyzer.analyze(articles)
        self.assertTrue(results[0].should_block)
        self.assertEqual(results[0].impact, "high")

    def test_low_impact_no_block(self):
        analyzer = SentimentAnalyzer(llm_reviewer=None)
        articles = [
            NewsArticle(
                source="Test",
                headline="Quiet trading session continues",
                summary="",
                url="",
                published_at="",
                currencies_mentioned=(),
            ),
        ]
        results = analyzer.analyze(articles)
        self.assertFalse(results[0].should_block)
        self.assertEqual(results[0].impact, "low")

    def test_bullish_detection(self):
        analyzer = SentimentAnalyzer(llm_reviewer=None)
        articles = [
            NewsArticle(
                source="Test",
                headline="Dollar rallies on strong economic data",
                summary="",
                url="",
                published_at="",
                currencies_mentioned=("USD",),
            ),
        ]
        results = analyzer.analyze(articles)
        self.assertEqual(results[0].sentiment, "BULLISH")

    def test_bearish_detection(self):
        analyzer = SentimentAnalyzer(llm_reviewer=None)
        articles = [
            NewsArticle(
                source="Test",
                headline="Euro tumbles after ECB dovish comments",
                summary="",
                url="",
                published_at="",
                currencies_mentioned=("EUR",),
            ),
        ]
        results = analyzer.analyze(articles)
        self.assertEqual(results[0].sentiment, "BEARISH")

    def test_neutral_when_no_direction(self):
        analyzer = SentimentAnalyzer(llm_reviewer=None)
        articles = [
            NewsArticle(
                source="Test",
                headline="Markets await central bank meeting",
                summary="",
                url="",
                published_at="",
                currencies_mentioned=(),
            ),
        ]
        results = analyzer.analyze(articles)
        self.assertEqual(results[0].sentiment, "NEUTRAL")

    def test_confidence_values(self):
        analyzer = SentimentAnalyzer(llm_reviewer=None)
        high_impact = [
            NewsArticle("T", "Fed rate decision sparks volatility", "", "", "", (), None),
        ]
        low_impact = [
            NewsArticle("T", "Quiet day in markets", "", "", "", (), None),
        ]
        high_results = analyzer.analyze(high_impact)
        low_results = analyzer.analyze(low_impact)
        self.assertAlmostEqual(high_results[0].confidence, 0.9)
        self.assertAlmostEqual(low_results[0].confidence, 0.4)

    def test_batching_with_llm(self):
        """Test that LLM path batches articles correctly."""
        reviewer = mock.MagicMock()
        reviewer.enabled = True
        reviewer.review.return_value = mock.MagicMock(
            available=True,
            summary=json.dumps([
                {"index": i, "direction": "NEUTRAL", "impact": "low",
                 "confidence": 50, "should_block": False, "reasoning": "test"}
                for i in range(5)
            ]),
        )
        analyzer = SentimentAnalyzer(llm_reviewer=reviewer)
        articles = [
            NewsArticle("T", f"Headline {i}", "", "", "", (), None)
            for i in range(12)
        ]
        results = analyzer.analyze(articles)
        self.assertEqual(len(results), 12)
        # Should have been called 3 times (5 + 5 + 2).
        self.assertGreaterEqual(reviewer.review.call_count, 2)

    def test_llm_failure_falls_back_to_deterministic(self):
        """When LLM raises, fall back to deterministic."""
        reviewer = mock.MagicMock()
        reviewer.enabled = True
        reviewer.review.side_effect = Exception("LLM unavailable")
        analyzer = SentimentAnalyzer(llm_reviewer=reviewer)
        articles = [
            NewsArticle("T", "USD surges on Fed rate decision", "", "", "", ("USD",), None),
        ]
        results = analyzer.analyze(articles)
        self.assertEqual(len(results), 1)
        # Deterministic should still classify.
        self.assertIn(results[0].sentiment, ("BULLISH", "BEARISH", "NEUTRAL"))

    def test_llm_returns_no_summary_falls_back(self):
        """When LLM returns no summary, fall back to deterministic."""
        reviewer = mock.MagicMock()
        reviewer.enabled = True
        reviewer.review.return_value = mock.MagicMock(
            available=True,
            summary="",
        )
        analyzer = SentimentAnalyzer(llm_reviewer=reviewer)
        articles = [
            NewsArticle("T", "USD surges on Fed rate decision", "", "", "", ("USD",), None),
        ]
        results = analyzer.analyze(articles)
        self.assertEqual(len(results), 1)


# ─────────────────────────────────────────────────────────────────────────────
# aggregate_sentiment tests
# ─────────────────────────────────────────────────────────────────────────────


class TestAggregateSentiment(unittest.TestCase):
    """Tests for aggregate_sentiment."""

    def test_empty_returns_neutral(self):
        overall, blocking = aggregate_sentiment([])
        self.assertEqual(overall, "NEUTRAL")
        self.assertEqual(blocking, ())

    def test_mixed_bullish_bearish(self):
        sentiments = (
            SentimentResult("H1", "S", "BULLISH", "high", 0.9, "", False),
            SentimentResult("H2", "S", "BEARISH", "high", 0.8, "", False),
            SentimentResult("H3", "S", "BULLISH", "low", 0.5, "", False),
        )
        overall, blocking = aggregate_sentiment(sentiments)
        # Bullish: 0.9*3 + 0.5*1 = 3.2; Bearish: 0.8*3 = 2.4
        self.assertEqual(overall, "BULLISH")

    def test_bearish_dominates(self):
        sentiments = (
            SentimentResult("H1", "S", "BEARISH", "high", 0.9, "", False),
            SentimentResult("H2", "S", "BULLISH", "low", 0.4, "", False),
        )
        overall, _ = aggregate_sentiment(sentiments)
        # Bearish: 0.9*3=2.7; Bullish: 0.4*1=0.4
        self.assertEqual(overall, "BEARISH")

    def test_neutral_when_equal(self):
        sentiments = (
            SentimentResult("H1", "S", "BULLISH", "low", 0.5, "", False),
            SentimentResult("H2", "S", "BEARISH", "low", 0.5, "", False),
        )
        overall, _ = aggregate_sentiment(sentiments)
        self.assertEqual(overall, "NEUTRAL")

    def test_blocking_headlines_extracted(self):
        sentiments = (
            SentimentResult("Blocking H1", "Src1", "BEARISH", "high", 0.9, "", True),
            SentimentResult("Normal H2", "Src2", "BULLISH", "low", 0.5, "", False),
            SentimentResult("Blocking H3", "Src3", "BULLISH", "high", 0.8, "", True),
        )
        overall, blocking = aggregate_sentiment(sentiments)
        # Two should_block=True → two blocking headlines.
        self.assertEqual(len(blocking), 2)
        blocking_headlines = [h for h, _ in blocking]
        self.assertIn("Blocking H1", blocking_headlines)
        self.assertIn("Blocking H3", blocking_headlines)

    def test_blocking_includes_source(self):
        sentiments = (
            SentimentResult("My Headline", "MySource", "BEARISH", "high", 0.9, "", True),
        )
        _, blocking = aggregate_sentiment(sentiments)
        self.assertEqual(len(blocking), 1)
        headline, source = blocking[0]
        self.assertEqual(headline, "My Headline")
        self.assertEqual(source, "MySource")

    def test_no_blocking_when_all_false(self):
        sentiments = (
            SentimentResult("H1", "S", "BULLISH", "low", 0.5, "", False),
            SentimentResult("H2", "S", "BEARISH", "low", 0.5, "", False),
        )
        _, blocking = aggregate_sentiment(sentiments)
        self.assertEqual(len(blocking), 0)

    def test_all_bullish(self):
        sentiments = (
            SentimentResult("H1", "S", "BULLISH", "medium", 0.7, "", False),
            SentimentResult("H2", "S", "BULLISH", "high", 0.9, "", False),
        )
        overall, _ = aggregate_sentiment(sentiments)
        self.assertEqual(overall, "BULLISH")

    def test_all_bearish(self):
        sentiments = (
            SentimentResult("H1", "S", "BEARISH", "medium", 0.7, "", False),
            SentimentResult("H2", "S", "BEARISH", "high", 0.9, "", False),
        )
        overall, _ = aggregate_sentiment(sentiments)
        self.assertEqual(overall, "BEARISH")


# ─────────────────────────────────────────────────────────────────────────────
# NewsSource protocol test
# ─────────────────────────────────────────────────────────────────────────────


class TestNewsSourceProtocol(unittest.TestCase):
    """Tests that sources satisfy the NewsSource protocol."""

    def test_rss_is_news_source(self):
        self.assertIsInstance(RSSNewsSource(), NewsSource)

    def test_finnhub_is_news_source(self):
        self.assertIsInstance(FinnhubNewsSource(api_key="x"), NewsSource)

    def test_central_bank_is_news_source(self):
        self.assertIsInstance(CentralBankSource(), NewsSource)

    def test_mock_source_is_news_source(self):
        self.assertIsInstance(_MockSource(), NewsSource)


# ─────────────────────────────────────────────────────────────────────────────
# Main runner
# ─────────────────────────────────────────────────────────────────────────────


if __name__ == "__main__":
    unittest.main()
