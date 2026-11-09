"""Integration tests for the agentic coordinator wiring.

The pure modules (LLM debate, portfolio optimiser, news aggregation, research
worker) have their own unit tests. This file covers the *seams*: what the
coordinator actually constructs, what it passes into ``run_cycle``, what it
attaches to ``PairAgentReport``, and — most importantly — that every advisory
layer stays downstream of the deterministic safety floor.

All tests are offline: fake gateway, no MT5, no network, no Tkinter.
"""
from __future__ import annotations

import contextlib
import dataclasses
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import desk_runtime
from agent_debate import DebateVerdict
from desk_agents import (
    Candle,
    Challenge,
    NewsItem,
    PairAnalysis,
    PairResearchAgent,
)
from desk_journal import DemoTradeJournal
from desk_llm_debate import DebateContext, LLMAgentOpinion, LLMDebateResult
from desk_news_sources import AggregatedNews, NewsAggregator, NewsArticle
from desk_order_result import parse_gateway_result
from desk_portfolio import PositionSizingResult
from desk_research_worker import ResearchWorker
from desk_runtime import DeskAgentCoordinator, PairAgentReport
from desk_strategy import BASELINE_STRATEGY
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    PairSnapshot,
)

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

def _news_item(headline: str, *, timestamp: int | None = None, source: str = "Finnhub"):
    return NewsItem(
        timestamp=int(time.time()) if timestamp is None else timestamp,
        source=source,
        headline=headline,
        summary="",
        url="https://example.test/news",
    )


def _article(headline: str, *, published_at: str = "2026-11-09T10:00:00Z"):
    return NewsArticle(
        source="RSS",
        headline=headline,
        summary="summary",
        url="https://example.test/rss",
        published_at=published_at,
        currencies_mentioned=("EUR", "USD"),
    )


def _aggregated(*articles: NewsArticle):
    return AggregatedNews(
        articles=tuple(articles),
        sentiments=(),
        overall_sentiment="NEUTRAL",
        blocking_headlines=(),
        summary="test aggregation",
    )


class _Gateway:
    """Fake broker: records every order and every risk percentage used."""

    def __init__(self):
        self.orders: list[str] = []
        self.place_calls: list[dict] = []
        self.calls = 0

    def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
        del symbols
        self.calls += 1
        server_now = 1_700_000_000 + self.calls * 300
        timeframes = {}
        for name, period in (("D1", 86_400), ("H4", 14_400), ("H1", 3_600),
                             ("M30", 1_800), ("M15", 900), ("M5", 300)):
            timeframes[name] = tuple(
                Candle(server_now - (50 - i) * period, 1.0, 1.01, 0.99, 1.0)
                for i in range(50)
            )
        pair = PairSnapshot(
            "EURUSD", "EURUSD", timeframes["H1"],
            bid=1.1, ask=1.1001, spread=0.0001,
            tick_size=0.0001, tick_value=10.0,
            volume_min=0.01, volume_max=10.0, volume_step=0.01,
            digits=5, stop_level=0.0, positions=(),
            candles_by_timeframe=timeframes, server_time=server_now,
        )
        account = AccountSnapshot(
            10_000, 10_000, 0, "USD", 77, free_margin=10_000
        )
        return BrokerSnapshot(account, (pair,))

    def calculate_demo_volume(self, pair, equity, risk_percent, stop_distance):
        del pair, equity, risk_percent, stop_distance
        return 0.01, "risk sized"

    def place_demo_buy(self, pair, analysis, *, risk_percent, reward_risk):
        del pair, analysis, reward_risk
        self.orders.append("buy")
        self.place_calls.append({"risk_percent": risk_percent})
        return "BUY EURUSD filled; ticket 345, volume 0.01."

    def place_demo_sell(self, pair, analysis, *, risk_percent, reward_risk):
        del pair, analysis, reward_risk
        self.orders.append("sell")
        self.place_calls.append({"risk_percent": risk_percent})
        return "SELL EURUSD filled; ticket 346, volume 0.01."

    def close_demo_position(self, ticket, symbol, volume=None):
        del ticket, symbol, volume
        return "closed"


class _News:
    def __init__(self, items=None, status="Finnhub: 1 Forex headline(s) retrieved."):
        self.items = list(items if items is not None else [_news_item("Forex markets update")])
        self.status = status

    def fetch(self):
        return list(self.items), self.status


class _Calendar:
    def fetch(self):
        return (), "FinanceCalendar: 0 high-impact event(s)."


def _analysis(signal: str = "BUY") -> PairAnalysis:
    return PairAnalysis(
        symbol="EURUSD",
        signal=signal,
        close=1.1,
        fast_sma=1.1,
        slow_sma=1.09,
        rsi=55.0,
        atr=0.001,
        stop_distance=0.002,
        session="London",
        reason="M5 trend alignment",
        confluence_score=0.85,
        strategy_id=BASELINE_STRATEGY,
    )


def _debate_result(verdict: str = "APPROVE") -> LLMDebateResult:
    return LLMDebateResult(
        verdict=verdict,
        confidence=0.75,
        rationale="Advisory written reasoning.",
        agent_opinions=(
            LLMAgentOpinion("Market Analyst", "APPROVE", 0.7, "trend aligned"),
        ),
        llm_available=True,
        fallback_used=False,
    )


def _sizing_result(adjusted: float = 0.1) -> PositionSizingResult:
    return PositionSizingResult(
        symbol="EURUSD",
        base_risk_percent=0.25,
        adjusted_risk_percent=adjusted,
        kelly_fraction=0.1,
        correlation_penalty=0.0,
        portfolio_var_contribution=0.0,
        reasons=("elevated portfolio VaR",),
    )


class WiringTestBase(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)

    def _coordinator(self, **overrides) -> DeskAgentCoordinator:
        options = dict(
            gateway=_Gateway(),
            news_agent=_News(),
            calendar_agent=_Calendar(),
            journal=DemoTradeJournal(self.root / "journal.sqlite3"),
            state_path=self.root / "risk.json",
            news_gate_mode="off",
        )
        options.update(overrides)
        return DeskAgentCoordinator(**options)

    def _force_signal(self, stack, coordinator, *, signal="BUY",
                      challenge_approved=True, debate_approved=True):
        """Replace the three deterministic gates with known outcomes."""
        stack.enter_context(mock.patch.object(
            PairResearchAgent, "analyze", return_value=_analysis(signal)
        ))
        stack.enter_context(mock.patch.object(
            coordinator.challenge_agent,
            "review",
            return_value=Challenge(
                challenge_approved,
                "APPROVED" if challenge_approved else "BLOCKED",
                () if challenge_approved else ("deterministic veto",),
            ),
        ))
        stack.enter_context(mock.patch.object(
            desk_runtime, "debate_signal",
            return_value=DebateVerdict(debate_approved, "test verdict"),
        ))

    @staticmethod
    def _run(coordinator: DeskAgentCoordinator):
        return coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.25,
            reward_risk=2.0,
            max_daily_loss_percent=2.0,
        )


# --------------------------------------------------------------------------- #
# Capability construction
# --------------------------------------------------------------------------- #

class CapabilityWiringTests(WiringTestBase):
    def test_all_agentic_capabilities_are_opt_in(self):
        coordinator = self._coordinator()
        self.assertFalse(coordinator.llm_debate_enabled)
        self.assertFalse(coordinator.portfolio_sizing_enabled)
        self.assertFalse(coordinator.multi_source_news_enabled)
        self.assertFalse(coordinator.research_worker_enabled)
        self.assertIsNone(coordinator.llm_debate_engine)
        self.assertIsNone(coordinator._news_aggregator)
        self.assertIsNone(coordinator._research_worker)
        self.assertIsNone(coordinator._last_portfolio_metrics)

    def test_enabled_capabilities_construct_real_components(self):
        proposals = self.root / "proposals"
        coordinator = self._coordinator(
            enable_llm_debate=True,
            enable_portfolio_sizing=True,
            enable_multi_source_news=True,
            enable_research_worker=True,
            research_proposals_dir=proposals,
        )
        self.assertTrue(coordinator.llm_debate_enabled)
        self.assertTrue(coordinator.portfolio_sizing_enabled)
        self.assertTrue(coordinator.multi_source_news_enabled)
        self.assertTrue(coordinator.research_worker_enabled)
        self.assertIsInstance(coordinator._news_aggregator, NewsAggregator)
        self.assertIsInstance(coordinator._research_worker, ResearchWorker)
        self.assertEqual(coordinator._research_worker.proposals_dir, proposals)
        self.assertEqual(coordinator._research_min_new_trades, 10)
        # The debate engine requires a configured local LLM; an unconfigured
        # reviewer still yields an engine (disabled) rather than a crash.
        self.assertIsNotNone(coordinator.llm_debate_engine)
        self.assertFalse(coordinator.llm_debate_engine.enabled)

    def test_report_carries_new_advisory_fields_with_safe_defaults(self):
        fields = {f.name: f for f in dataclasses.fields(PairAgentReport)}
        self.assertIn("llm_debate", fields)
        self.assertIn("portfolio_sizing", fields)
        self.assertIsNone(fields["llm_debate"].default)
        self.assertIsNone(fields["portfolio_sizing"].default)

    def test_component_construction_failure_never_breaks_coordinator(self):
        with mock.patch.object(
            desk_runtime, "NewsAggregator", side_effect=RuntimeError("no feeds")
        ), mock.patch.object(
            desk_runtime, "ResearchWorker", side_effect=RuntimeError("no dir")
        ), mock.patch.object(
            desk_runtime, "LLMDebateEngine", side_effect=RuntimeError("no model")
        ):
            coordinator = self._coordinator(
                enable_llm_debate=True,
                enable_multi_source_news=True,
                enable_research_worker=True,
                research_proposals_dir=self.root / "proposals",
            )
        self.assertIsNone(coordinator.llm_debate_engine)
        self.assertIsNone(coordinator._news_aggregator)
        self.assertIsNone(coordinator._research_worker)


# --------------------------------------------------------------------------- #
# LLM debate seam
# --------------------------------------------------------------------------- #

class LLMDebateWiringTests(WiringTestBase):
    def _debate_kwargs(self, **overrides):
        options = dict(
            pair=SimpleNamespace(
                requested_symbol="EURUSD", candles_by_timeframe={}
            ),
            analysis=SimpleNamespace(
                signal="BUY", strategy_id=BASELINE_STRATEGY,
                confluence_score=0.85, stop_distance=0.002,
            ),
            challenge=SimpleNamespace(approved=True, reasons=("spread ok",)),
            regime=SimpleNamespace(regime="trend", bias="bullish", confidence=70.0),
            thesis=SimpleNamespace(thesis="Continuation", invalidation=("1.09",)),
            session=SimpleNamespace(session="London", is_liquid=True),
            exposure=SimpleNamespace(largest_bucket="USD", largest_bucket_value=0.5),
            memory_review=SimpleNamespace(message="No comparable setups"),
            matched_news=(_news_item("ECB holds rates"),),
            risk_check=SimpleNamespace(blocked=False),
            recent_win_rate=0.6,
            recent_drawdown_r=1.0,
            reward_risk=2.0,
        )
        options.update(overrides)
        return options

    def test_debate_builds_structured_context_and_returns_result(self):
        coordinator = self._coordinator(enable_llm_debate=True)
        result = _debate_result()
        coordinator.llm_debate_engine = mock.Mock()
        coordinator.llm_debate_engine.debate.return_value = result
        self.assertIs(coordinator._run_llm_debate(**self._debate_kwargs()), result)
        context = coordinator.llm_debate_engine.debate.call_args.args[0]
        self.assertIsInstance(context, DebateContext)
        self.assertEqual(context.symbol, "EURUSD")
        self.assertEqual(context.signal, "BUY")
        self.assertTrue(context.risk_ok)
        self.assertEqual(context.news_headlines, ("ECB holds rates",))
        self.assertIn("trend", context.regime)
        self.assertEqual(context.recent_win_rate, 0.6)

    def test_debate_context_marks_deterministic_veto_as_not_risk_ok(self):
        coordinator = self._coordinator(enable_llm_debate=True)
        coordinator.llm_debate_engine = mock.Mock()
        coordinator.llm_debate_engine.debate.return_value = _debate_result("REJECT")
        kwargs = self._debate_kwargs(
            challenge=SimpleNamespace(approved=False, reasons=("risk veto",)),
        )
        coordinator._run_llm_debate(**kwargs)
        context = coordinator.llm_debate_engine.debate.call_args.args[0]
        self.assertFalse(context.risk_ok)
        self.assertIn("risk veto", context.risk_reason)

    def test_debate_is_skipped_for_wait_signals_and_without_engine(self):
        coordinator = self._coordinator(enable_llm_debate=True)
        self.assertIsNone(
            coordinator._run_llm_debate(**self._debate_kwargs(
                analysis=SimpleNamespace(
                    signal="WAIT", strategy_id=BASELINE_STRATEGY,
                    confluence_score=0.0, stop_distance=None,
                ),
            ))
        )
        coordinator.llm_debate_engine = None
        self.assertIsNone(coordinator._run_llm_debate(**self._debate_kwargs()))

    def test_debate_failure_degrades_to_none(self):
        coordinator = self._coordinator(enable_llm_debate=True)
        coordinator.llm_debate_engine = mock.Mock()
        coordinator.llm_debate_engine.debate.side_effect = RuntimeError("Ollama down")
        self.assertIsNone(coordinator._run_llm_debate(**self._debate_kwargs()))

    def test_llm_approval_cannot_override_a_deterministic_veto(self):
        coordinator = self._coordinator(enable_llm_debate=True)
        result = _debate_result("APPROVE")
        coordinator.llm_debate_engine = mock.Mock()
        coordinator.llm_debate_engine.debate.return_value = result
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator, challenge_approved=False)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIs(cycle.reports[0].llm_debate, result)
        self.assertIn("BLOCKED", cycle.reports[0].action)
        # The advisory result said APPROVE but the deterministic floor won.
        self.assertEqual(result.verdict, "APPROVE")

    def test_debate_result_is_attached_to_report_on_an_approved_cycle(self):
        coordinator = self._coordinator(enable_llm_debate=True)
        result = _debate_result("REJECT")
        coordinator.llm_debate_engine = mock.Mock()
        coordinator.llm_debate_engine.debate.return_value = result
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertIs(cycle.reports[0].llm_debate, result)
        # A REJECT advisory still does not veto a deterministically approved
        # trade: the LLM layer is advisory in BOTH directions.
        self.assertEqual(coordinator.gateway.orders, ["buy"])


# --------------------------------------------------------------------------- #
# Portfolio sizing seam
# --------------------------------------------------------------------------- #

class PortfolioWiringTests(WiringTestBase):
    def test_disabled_sizing_returns_base_risk_unchanged(self):
        coordinator = self._coordinator()
        broker = coordinator.gateway.read_snapshot(("EURUSD",))
        self.assertEqual(
            coordinator._adjust_risk_for_portfolio(
                symbol="EURUSD", base_risk_percent=0.25, broker=broker
            ),
            (0.25, None),
        )

    def test_snapshot_is_built_from_desk_positions_and_tolerates_missing_margin(self):
        coordinator = self._coordinator(enable_portfolio_sizing=True)
        broker = coordinator.gateway.read_snapshot(("EURUSD",))
        position = SimpleNamespace(
            magic=DESK_MAGIC, symbol="EURUSD", side="BUY", volume=0.1,
            entry_price=1.1, current_price=1.2, stop_loss=1.09,
            take_profit=1.3,
        )
        # PairSnapshot / BrokerSnapshot are frozen dataclasses.
        pair = dataclasses.replace(broker.pairs[0], positions=(position,))
        account = dataclasses.replace(broker.account, free_margin=None)
        broker = dataclasses.replace(broker, account=account, pairs=(pair,))
        snapshot = coordinator._compute_portfolio_snapshot(broker)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.equity, 10_000.0)
        self.assertEqual(snapshot.free_margin, 0.0)
        self.assertEqual(len(snapshot.open_positions), 1)
        self.assertEqual(snapshot.open_positions[0].symbol, "EURUSD")

    def test_real_optimizer_is_downward_only_and_caches_metrics(self):
        coordinator = self._coordinator(enable_portfolio_sizing=True)
        broker = coordinator.gateway.read_snapshot(("EURUSD",))
        adjusted, result = coordinator._adjust_risk_for_portfolio(
            symbol="EURUSD", base_risk_percent=0.5, broker=broker
        )
        self.assertLessEqual(adjusted, 0.5)
        self.assertGreaterEqual(adjusted, 0.0)
        self.assertIsNotNone(result)
        self.assertIsNotNone(coordinator._last_portfolio_metrics)

    def test_coordinator_clamps_a_misbehaving_optimizer(self):
        coordinator = self._coordinator(enable_portfolio_sizing=True)
        broker = coordinator.gateway.read_snapshot(("EURUSD",))
        with mock.patch.object(
            desk_runtime, "optimize_position_size",
            return_value=_sizing_result(adjusted=9.0),
        ):
            adjusted, result = coordinator._adjust_risk_for_portfolio(
                symbol="EURUSD", base_risk_percent=0.25, broker=broker
            )
        self.assertEqual(adjusted, 0.25)
        self.assertEqual(result.adjusted_risk_percent, 0.25)

    def test_adjusted_risk_reaches_the_order_and_the_report(self):
        coordinator = self._coordinator(enable_portfolio_sizing=True)
        sizing = _sizing_result(0.1)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            stack.enter_context(mock.patch.object(
                desk_runtime, "optimize_position_size", return_value=sizing
            ))
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy"])
        self.assertEqual(coordinator.gateway.place_calls[-1]["risk_percent"], 0.1)
        self.assertEqual(
            cycle.reports[0].portfolio_sizing.adjusted_risk_percent, 0.1
        )


# --------------------------------------------------------------------------- #
# Multi-source news seam
# --------------------------------------------------------------------------- #

class MultiSourceNewsWiringTests(WiringTestBase):
    def test_disabled_enrichment_returns_the_original_headlines(self):
        coordinator = self._coordinator()
        original = [_news_item("Existing headline")]
        enriched = coordinator._enrich_news(original, ("EURUSD",))
        self.assertEqual(enriched, original)
        self.assertIs(enriched, original)

    def test_enrichment_preserves_real_publish_time_and_url(self):
        coordinator = self._coordinator(enable_multi_source_news=True)
        coordinator._news_aggregator = mock.Mock()
        coordinator._news_aggregator.fetch_all.return_value = _aggregated(
            _article("ECB signals easing", published_at="2026-11-09T10:00:00Z")
        )
        enriched = coordinator._enrich_news(
            [_news_item("Existing headline")], ("EURUSD",)
        )
        self.assertEqual(len(enriched), 2)
        extra = enriched[1]
        self.assertEqual(extra.headline, "ECB signals easing")
        self.assertEqual(extra.source, "RSS")
        self.assertEqual(extra.url, "https://example.test/rss")
        # Regression: fetch time used to be substituted for publish time, and
        # the missing required `url` field made every enrichment raise.
        self.assertLess(extra.timestamp, int(time.time()) - 60)
        self.assertNotEqual(extra.timestamp, 0)

    def test_enrichment_deduplicates_and_caps_at_fifteen(self):
        coordinator = self._coordinator(enable_multi_source_news=True)
        coordinator._news_aggregator = mock.Mock()
        articles = [_article(f"Headline {i}") for i in range(25)]
        coordinator._news_aggregator.fetch_all.return_value = _aggregated(*articles)
        base = [_news_item("Headline 0")]
        enriched = coordinator._enrich_news(base, ("EURUSD",))
        self.assertEqual(len(enriched), 16)  # 1 original + 15 new
        self.assertEqual(len({h.headline for h in enriched}), 16)

    def test_undated_articles_are_never_marked_fresh(self):
        coordinator = self._coordinator(enable_multi_source_news=True)
        self.assertEqual(coordinator._published_timestamp("not-a-date"), 0)
        self.assertEqual(coordinator._published_timestamp(""), 0)
        self.assertGreater(
            coordinator._published_timestamp("2026-11-09T10:00:00Z"), 0
        )

    def test_aggregator_failure_falls_back_to_primary_headlines(self):
        coordinator = self._coordinator(enable_multi_source_news=True)
        coordinator._news_aggregator = mock.Mock()
        coordinator._news_aggregator.fetch_all.side_effect = RuntimeError("feeds down")
        original = [_news_item("Primary headline")]
        self.assertEqual(
            coordinator._enrich_news(original, ("EURUSD",)), original
        )

    def test_enriched_headlines_cannot_manufacture_news_availability(self):
        """A dead primary feed must still fail closed with news gate `required`."""
        coordinator = self._coordinator(
            enable_multi_source_news=True,
            news_agent=_News(items=[], status="Finnhub: 0 Forex headline(s) retrieved."),
            news_gate_mode="required",
        )
        coordinator._news_aggregator = mock.Mock()
        coordinator._news_aggregator.fetch_all.return_value = _aggregated(
            _article("Fresh RSS story but primary feed is dead",
                     published_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        )
        captured = []
        real_review = coordinator.challenge_agent.review

        def _review(*args, **kwargs):
            captured.append((args, kwargs))
            return real_review(*args, **kwargs)

        with mock.patch.object(
            coordinator.challenge_agent, "review", side_effect=_review
        ):
            cycle = self._run(coordinator)
        self.assertTrue(captured)
        args, kwargs = captured[0]
        self.assertFalse(kwargs["news_available"])
        self.assertIn("no fresh", cycle.news_status)
        # Enriched articles are still handed to the challenger as context
        # (headlines are the third positional argument).
        self.assertEqual(len(args[2]), 1)

    def test_live_primary_feed_keeps_news_available_true(self):
        coordinator = self._coordinator(news_gate_mode="required")
        captured = []
        real_review = coordinator.challenge_agent.review

        def _review(*args, **kwargs):
            captured.append((args, kwargs))
            return real_review(*args, **kwargs)

        with mock.patch.object(
            coordinator.challenge_agent, "review", side_effect=_review
        ):
            self._run(coordinator)
        self.assertTrue(captured[0][1]["news_available"])


# --------------------------------------------------------------------------- #
# Research worker seam
# --------------------------------------------------------------------------- #

class ResearchWorkerWiringTests(WiringTestBase):
    def _learning(self, *, total=12, reflections=12, win_rate=60.0):
        return SimpleNamespace(
            total_trades=total,
            recent_reflections=tuple(
                SimpleNamespace(net_r=1.0) for _ in range(reflections)
            ),
            win_rate=win_rate,
        )

    def test_disabled_worker_writes_nothing(self):
        coordinator = self._coordinator()
        with mock.patch.object(
            coordinator.journal, "learning_report", return_value=self._learning()
        ):
            coordinator._maybe_run_research_cycle(account_login=77)
        self.assertEqual(list(self.root.glob("**/*proposal*")), [])

    def test_enough_new_trades_generate_bounded_human_gated_proposals(self):
        proposals = self.root / "proposals"
        coordinator = self._coordinator(
            enable_research_worker=True,
            research_proposals_dir=proposals,
        )
        with mock.patch.object(
            coordinator.journal, "learning_report", return_value=self._learning()
        ):
            coordinator._maybe_run_research_cycle(account_login=77)
        created = ResearchWorker(proposals).list_proposals()
        self.assertGreaterEqual(len(created), 1)
        self.assertLessEqual(len(created), 3)
        self.assertTrue(all(p.status == "proposed" for p in created))
        self.assertTrue(all(p.approved_by is None for p in created))
        self.assertEqual(coordinator._research_last_trade_count, 12)

    def test_second_cycle_with_no_new_trades_does_not_duplicate_proposals(self):
        proposals = self.root / "proposals"
        coordinator = self._coordinator(
            enable_research_worker=True,
            research_proposals_dir=proposals,
        )
        with mock.patch.object(
            coordinator.journal, "learning_report", return_value=self._learning()
        ):
            coordinator._maybe_run_research_cycle(account_login=77)
            first = len(ResearchWorker(proposals).list_proposals())
            coordinator._maybe_run_research_cycle(account_login=77)
        self.assertEqual(len(ResearchWorker(proposals).list_proposals()), first)

    def test_insufficient_outcomes_never_produces_a_proposal(self):
        proposals = self.root / "proposals"
        coordinator = self._coordinator(
            enable_research_worker=True,
            research_proposals_dir=proposals,
        )
        with mock.patch.object(
            coordinator.journal, "learning_report",
            return_value=self._learning(reflections=3),
        ):
            coordinator._maybe_run_research_cycle(account_login=77)
        self.assertEqual(ResearchWorker(proposals).list_proposals(), ())
        self.assertEqual(coordinator._research_last_trade_count, 0)

    def test_proposals_stay_inside_the_sandbox_directory(self):
        proposals = self.root / "proposals"
        coordinator = self._coordinator(
            enable_research_worker=True,
            research_proposals_dir=proposals,
        )
        with mock.patch.object(
            coordinator.journal, "learning_report", return_value=self._learning()
        ):
            coordinator._maybe_run_research_cycle(account_login=77)
        files = [p for p in proposals.rglob("*") if p.is_file()]
        self.assertTrue(files)
        self.assertTrue(all(proposals in p.parents for p in files))
        self.assertFalse((ROOT / "research_proposals").exists())


# --------------------------------------------------------------------------- #
# Order-result parser seam (called on EVERY successful order)
# --------------------------------------------------------------------------- #

class OrderResultParsingTests(unittest.TestCase):
    def test_real_gateway_fill_strings_parse_without_crashing_the_cycle(self):
        cases = (
            (
                "BUY EURUSD filled; ticket 345, volume 0.01, entry 1.1001, "
                "SL 1.0980, TP 1.1020. Risk sized.",
                345, 0.01, 1.1001,
            ),
            (
                "TEST COMPLETE: BUY EURUSD was filled and immediately closed; "
                "ticket 99, volume 0.01. Test order.",
                99, 0.01, None,
            ),
            (
                "Position 7 partially closed; volume 0.05.",
                7, 0.05, None,
            ),
        )
        for raw, ticket, volume, price in cases:
            with self.subTest(raw=raw):
                result = parse_gateway_result(raw)
                self.assertTrue(result.is_filled)
                self.assertEqual(result.ticket, ticket)
                self.assertEqual(result.fill_volume, volume)
                self.assertEqual(result.price, price)

    def test_trailing_full_stop_is_not_swallowed_into_a_number(self):
        result = parse_gateway_result(
            "BUY EURUSD filled; ticket 1, volume 0.01."
        )
        self.assertEqual(result.fill_volume, 0.01)
        self.assertEqual(result.ticket, 1)

    def test_explicit_ticket_wins_over_position_number_in_appended_prose(self):
        result = parse_gateway_result(
            "BUY EURUSD filled; ticket 345, volume 0.01, entry 1.1001. "
            "Position 999 was not closed."
        )
        self.assertEqual(result.ticket, 345)
        self.assertEqual(result.fill_volume, 0.01)

    def test_blocked_rejected_and_unknown_results_degrade_safely(self):
        self.assertTrue(parse_gateway_result("BLOCKED: risk guard").is_blocked)
        self.assertTrue(parse_gateway_result(
            "Order rejected; retcode 10027"
        ).is_blocked)
        self.assertTrue(parse_gateway_result("").is_unknown)


# --------------------------------------------------------------------------- #
# Config / safety-floor seams
# --------------------------------------------------------------------------- #

class ConfigAndSafetyTests(WiringTestBase):
    AGENTIC_FLAGS = (
        "FOREX_LLM_DEBATE",
        "FOREX_PORTFOLIO_SIZING",
        "FOREX_MULTI_SOURCE_NEWS",
        "FOREX_RESEARCH_WORKER",
        "FOREX_EDGE_DECAY",
        "FOREX_EDGE_DECAY_MODE",
        "FOREX_REGIME_STRATEGY",
        "FOREX_SESSION_GATE",
        "FOREX_SHARED_FILTERS",
        "FOREX_PLAYBOOK_SIGNALS",
    )

    def test_env_example_documents_every_agentic_flag(self):
        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        for flag in self.AGENTIC_FLAGS:
            self.assertIn(flag, text, flag)
        for flag in ("FOREX_ALLOW_LIVE", "FOREX_POLL_SECONDS", "FOREX_RSS_FEEDS"):
            self.assertIn(flag, text, flag)

    def test_both_entry_points_read_the_same_agentic_flags(self):
        for name in ("native_desk.py", "desk_headless.py"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for flag in self.AGENTIC_FLAGS:
                self.assertIn(flag, text, f"{flag} missing from {name}")

    def test_every_advisory_layer_still_respects_the_demo_forward_gate(self):
        coordinator = self._coordinator(
            enable_llm_debate=True,
            enable_portfolio_sizing=True,
            enable_multi_source_news=True,
            enable_research_worker=True,
            research_proposals_dir=self.root / "proposals",
            enforce_demo_forward_gate=True,
        )
        # Keep the suite fully offline: the real aggregator would try RSS feeds.
        coordinator._news_aggregator = mock.Mock()
        coordinator._news_aggregator.fetch_all.return_value = _aggregated()
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("Demo-forward gate", cycle.bot_status)

    def test_disabled_capabilities_leave_reports_clean(self):
        coordinator = self._coordinator()
        cycle = self._run(coordinator)
        report = cycle.reports[0]
        self.assertIsNone(report.llm_debate)
        self.assertIsNone(report.portfolio_sizing)
        self.assertEqual(coordinator.gateway.orders, [])


if __name__ == "__main__":
    unittest.main()
