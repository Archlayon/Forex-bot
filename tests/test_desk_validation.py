import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence
from unittest import mock

from desk_agents import (
    CalendarEvent,
    Candle,
    ChallengeAgent,
    FinanceCalendarAgent,
    PairAnalysis,
    relevant_high_impact_events,
)
from desk_backtest import (
    BacktestCosts,
    BacktestTrade,
    PortfolioInstrument,
    _portfolio_metrics,
    _PortfolioTrade,
    _simulate_window,
    _simulate_window_trades,
    format_portfolio_validation_report,
    run_portfolio_validation,
    run_strategy_validation,
)
from desk_journal import DemoTradeJournal
from desk_learning import TradeTick, analyze_trade_path
from desk_strategy import trend_direction
from local_llm_advisor import LocalLLMReviewer
from mt5_demo import DESK_MAGIC, DemoDeal, MT5DemoGateway


def validation_bars():
    m5 = []
    for index in range(18_000):
        step = (index % 240) // 40
        price = 1.1 + (index // 240) * 0.0008 + step * 0.001
        m5.append(
            Candle(
                index * 300,
                price,
                price + 0.0002,
                price - 0.0002,
                price,
                1,
            )
        )

    def higher_timeframe(period, count, offset=0):
        return tuple(
            Candle(
                index * period + offset,
                1.1 + index * 0.0001,
                1.1002 + index * 0.0001,
                1.0998 + index * 0.0001,
                1.1 + index * 0.0001,
                1,
            )
            for index in range(count)
        )

    return (
        higher_timeframe(24 * 3600, 120),
        higher_timeframe(4 * 3600, 500),
        higher_timeframe(3600, 2000),
        higher_timeframe(1800, 4000),
        higher_timeframe(900, 8000),
        tuple(m5),
    )


class CalendarTimedEventTests(unittest.TestCase):
    def test_calendar_parser_reads_timed_event_and_requests_one_week(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                _ = args
                return False

            def read(self):
                return json.dumps(
                    {
                        "total": 1,
                        "events": [
                            {
                                "date": "2026-03-10",
                                "release_at_utc": "2026-03-10T08:30:00+00:00",
                                "country": "US",
                                "impact": "high",
                                "name": "Inflation",
                                "actual": None,
                                "consensus": "2.5%",
                                "prior": "2.4%",
                            }
                        ]
                    }
                ).encode()

        now = datetime(2026, 3, 10, 7, 0, tzinfo=timezone.utc)
        with mock.patch(
            "urllib.request.urlopen", return_value=Response()
        ) as opener:
            events, status = FinanceCalendarAgent().fetch(now=now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].country, "US")
        self.assertEqual(events[0].timestamp, int(datetime(2026, 3, 10, 8, 30, tzinfo=timezone.utc).timestamp()))
        self.assertIn("1 high-impact event(s)", status)
        self.assertIn("from=2026-03-10", opener.call_args.args[0].full_url)
        self.assertIn("country=US%2CGB%2CJP%2CEU", opener.call_args.args[0].full_url)
        self.assertNotIn("token=", opener.call_args.args[0].full_url)

class BacktestPointInTimeTests(unittest.TestCase):
    def test_backtest_uses_only_closed_higher_timeframe_bars(self):
        periods = (24 * 3600, 4 * 3600, 3600, 1800, 900)

        def candles(period, count):
            return tuple(
                Candle(index * period, 1.1, 1.101, 1.099, 1.1, 1)
                for index in range(count)
            )

        daily, h4, h1, m30, m15 = (
            candles(period, count)
            for period, count in zip(periods, (52, 320, 1300, 2500, 5000))
        )
        m5 = candles(300, 14_403)
        decision_indices = []
        observed_timeframe_indices = []

        def track_trend(values, end):
            observed_timeframe_indices.append(end)
            return trend_direction(values, end)

        def record_signal(*args, **kwargs):
            _ = kwargs
            decision_indices.append((args[7], tuple(observed_timeframe_indices[-5:])))
            return None

        with (
            mock.patch(
                "desk_backtest.trend_direction",
                side_effect=track_trend,
            ),
            mock.patch(
                "desk_backtest.strategy_signal",
                side_effect=record_signal,
            ),
        ):
            _simulate_window_trades(
                daily,
                h4,
                h1,
                m30,
                m15,
                m5,
                start_index=14_400,
                end_index=14_403,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=2,
                costs=BacktestCosts(),
            )

        self.assertEqual(len(decision_indices), 2)
        decision_time = m5[14_400].timestamp + 300
        expected_indices = tuple(
            max(
                index
                for index, bar in enumerate(timeframe)
                if bar.timestamp + period <= decision_time
            )
            for timeframe, period in zip(
                (daily, h4, h1, m30, m15),
                periods,
            )
        )
        self.assertEqual(decision_indices[0], (14_400, expected_indices))
        self.assertEqual(decision_indices[0][1][0], 49)
        self.assertEqual(decision_indices[0][1][2], 1199)

class CalendarDateOnlyValidationTests(unittest.TestCase):
    def test_calendar_parser_keeps_date_only_event_and_blocks_full_utc_day(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                _ = args
                return False

            def read(self):
                return json.dumps(
                    {
                        "total": 1,
                        "events": [
                            {
                                "date": "2026-03-10",
                                "all_day": True,
                                "time_precision": "date",
                                "country": "EU",
                                "impact": "high",
                                "name": "Eurozone CPI",
                                "data_stale": False,
                            }
                        ],
                    }
                ).encode()

        with mock.patch("urllib.request.urlopen", return_value=Response()):
            events, status = FinanceCalendarAgent().fetch(
                now=datetime(2026, 3, 10, 7, 0, tzinfo=timezone.utc)
            )
        self.assertTrue(events[0].all_day)
        self.assertIn("Date-only events", status)
        self.assertEqual(
            [event.event for event in relevant_high_impact_events(
                "EURUSD", events, now=int(datetime(2026, 3, 10, 23, 59, tzinfo=timezone.utc).timestamp())
            )],
            ["Eurozone CPI"],
        )
        self.assertEqual(
            relevant_high_impact_events(
                "EURUSD",
                events,
                now=int(datetime(2026, 3, 11, 0, 0, tzinfo=timezone.utc).timestamp()),
            ),
            (),
        )

    def test_high_impact_event_window_is_pair_specific_and_time_bounded(self):
        now = 1_800_000_000
        events = (
            CalendarEvent(now + 600, "US", "high", "Fed decision", "", "", ""),
            CalendarEvent(now + 600, "GB", "high", "BoE decision", "", "", ""),
            CalendarEvent(now + 600, "US", "medium", "Retail sales", "", "", ""),
            CalendarEvent(now + 1900, "US", "high", "Later release", "", "", ""),
        )
        relevant = relevant_high_impact_events("EURUSD", events, now=now)
        self.assertEqual([event.event for event in relevant], ["Fed decision"])

    def test_calendar_with_stale_high_impact_event_is_not_marked_available(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                _ = args
                return False

            def read(self):
                return json.dumps(
                    {
                        "total": 1,
                        "events": [
                            {
                                "date": "2026-03-10",
                                "release_at_utc": "2026-03-10T08:30:00+00:00",
                                "country": "US",
                                "impact": "high",
                                "name": "Inflation",
                                "data_stale": True,
                            }
                        ]
                    }
                ).encode()

        agent = FinanceCalendarAgent()
        with mock.patch("urllib.request.urlopen", return_value=Response()):
            _, status = agent.fetch(now=datetime(2026, 3, 10, 7, 0, tzinfo=timezone.utc))
        self.assertIn("FinanceCalendar incomplete", status)
        self.assertFalse(status.startswith("FinanceCalendar:"))

    def test_challenger_fails_closed_for_missing_calendar_and_blocks_event_window(self):
        analysis = PairAnalysis(
            "EURUSD",
            "BUY",
            1.1,
            1.11,
            1.10,
            55,
            0.01,
            0.015,
            "London",
            "cross",
        )
        now = 1_800_000_000
        unavailable = ChallengeAgent().review(
            analysis,
            0.0001,
            [],
            news_available=True,
            calendar_available=False,
            current_time=now,
        )
        self.assertFalse(unavailable.approved)
        self.assertTrue(any("calendar is unavailable" in reason for reason in unavailable.reasons))
        blocked = ChallengeAgent().review(
            analysis,
            0.0001,
            [],
            news_available=True,
            calendar_available=True,
            calendar_events=(
                CalendarEvent(now + 300, "US", "high", "Fed decision", "", "", ""),
            ),
            current_time=now,
        )
        self.assertFalse(blocked.approved)
        self.assertTrue(any("Fed decision" in reason for reason in blocked.reasons))

    def _make_analysis(self, symbol: str = "EURUSD") -> PairAnalysis:
        return PairAnalysis(
            symbol,
            "BUY",
            1.1,
            1.11,
            1.10,
            55,
            0.01,
            0.015,
            "London",
            "cross",
        )

    def test_challenger_blocks_when_calendar_unavailable(self):
        now = 1_800_000_000
        result = ChallengeAgent().review(
            self._make_analysis(),
            0.0001,
            [],
            news_available=True,
            calendar_available=False,
            current_time=now,
        )
        self.assertFalse(result.approved)
        self.assertTrue(
            any("calendar is unavailable" in r for r in result.reasons),
            f"Expected calendar-unavailable block, got: {result.reasons}",
        )

    def test_challenger_blocks_when_high_impact_event_in_window(self):
        now = 1_800_000_000
        result = ChallengeAgent().review(
            self._make_analysis(),
            0.0001,
            [],
            news_available=True,
            calendar_available=True,
            calendar_events=(
                CalendarEvent(now + 300, "US", "high", "Fed decision", "", "", ""),
            ),
            current_time=now,
        )
        self.assertFalse(result.approved)
        self.assertTrue(
            any("Fed decision" in r for r in result.reasons),
            f"Expected Fed decision block, got: {result.reasons}",
        )

    def test_challenger_blocks_when_news_interpreter_disabled(self):
        now = 1_800_000_000
        agent = ChallengeAgent(local_llm_reviewer=LocalLLMReviewer(enabled=False))
        result = agent.review(
            self._make_analysis(),
            0.0001,
            [],
            news_available=True,
            calendar_available=True,
            current_time=now,
        )
        self.assertFalse(result.approved)
        self.assertTrue(
            any("News interpreter is off" in r for r in result.reasons),
            f"Expected news-interpreter-off block, got: {result.reasons}",
        )

    def test_challenger_blocks_when_news_feed_unavailable(self):
        now = 1_800_000_000
        agent = ChallengeAgent(local_llm_reviewer=LocalLLMReviewer(enabled=True))
        result = agent.review(
            self._make_analysis(),
            0.0001,
            [],
            news_available=False,
            calendar_available=True,
            current_time=now,
        )
        self.assertFalse(result.approved)
        self.assertTrue(
            any("News feed is unavailable" in r for r in result.reasons),
            f"Expected news-feed-unavailable block, got: {result.reasons}",
        )

    def test_challenger_blocks_when_reviewer_raises(self):
        now = 1_800_000_000

        class FailingReviewer(LocalLLMReviewer):
            def review(self, setup, *, purpose="setup"):
                raise RuntimeError("LLM is on fire")

        agent = ChallengeAgent(local_llm_reviewer=FailingReviewer(enabled=True))
        result = agent.review(
            self._make_analysis(),
            0.0001,
            [SimpleNamespace(headline="Eurozone CPI beats expectations")],
            news_available=True,
            calendar_available=True,
            current_time=now,
        )
        self.assertFalse(result.approved)
        self.assertTrue(
            any("News interpretation failed" in r or "LLM news block" in r for r in result.reasons),
            f"Expected reviewer-failure block, got: {result.reasons}",
        )

    def test_challenger_blocks_unmapped_symbol(self):
        now = 1_800_000_000
        result = ChallengeAgent().review(
            self._make_analysis("EURUSD.m"),
            0.0001,
            [],
            news_available=True,
            calendar_available=True,
            current_time=now,
        )
        self.assertFalse(result.approved)
        self.assertTrue(
            any("No currency mapping" in r for r in result.reasons),
            f"Expected unmapped-symbol block, got: {result.reasons}",
        )

    def test_challenger_allows_entry_when_news_gate_off(self):
        now = 1_800_000_000
        agent = ChallengeAgent(news_gate_mode="off")
        result = agent.review(
            self._make_analysis(),
            0.0001,
            [],
            news_available=False,
            calendar_available=True,
            current_time=now,
        )
        self.assertTrue(result.approved)
        self.assertTrue(
            any("News gate is set to off" in r for r in result.reasons),
            f"Expected news-gate-off notice, got: {result.reasons}",
        )

    def test_challenger_rejects_invalid_news_gate_mode(self):
        with self.assertRaises(ValueError):
            ChallengeAgent(news_gate_mode="permissive")


class HistoricalStrategyValidationTests(unittest.TestCase):
    def test_portfolio_metrics_apply_position_cap_and_compound_risk(self):
        metrics = _portfolio_metrics(
            (
                _PortfolioTrade(
                    "EURUSD",
                    BacktestTrade("BUY", 0, 10, 1, "target"),
                ),
                _PortfolioTrade(
                    "GBPUSD",
                    BacktestTrade("SELL", 0, 20, -1, "stop"),
                ),
            ),
            starting_equity=10_000,
            risk_percent=1,
            max_open_positions=1,
            daily_loss_percent=5,
            overall_loss_percent=10,
            unresolved=0,
        )

        self.assertEqual(metrics.trades, 1)
        self.assertEqual(metrics.skipped_entries, 1)
        self.assertAlmostEqual(metrics.ending_equity or 0, 10_100)
        self.assertAlmostEqual(metrics.return_percent or 0, 1)

        compounded = _portfolio_metrics(
            (
                _PortfolioTrade(
                    "EURUSD",
                    BacktestTrade("BUY", 0, 10, 1, "target"),
                ),
                _PortfolioTrade(
                    "GBPUSD",
                    BacktestTrade("BUY", 10, 20, 1, "target"),
                ),
            ),
            starting_equity=10_000,
            risk_percent=1,
            max_open_positions=3,
            daily_loss_percent=5,
            overall_loss_percent=10,
            unresolved=0,
        )
        self.assertEqual(compounded.trades, 2)
        self.assertAlmostEqual(compounded.ending_equity or 0, 10_201)

    def test_portfolio_daily_and_overall_stops_block_future_entries(self):
        daily_stopped = _portfolio_metrics(
            (
                _PortfolioTrade(
                    "EURUSD",
                    BacktestTrade("SELL", 0, 10, -6, "stop"),
                ),
                _PortfolioTrade(
                    "GBPUSD",
                    BacktestTrade("BUY", 11, 20, 1, "target"),
                ),
            ),
            starting_equity=10_000,
            risk_percent=1,
            max_open_positions=3,
            daily_loss_percent=5,
            overall_loss_percent=10,
            unresolved=0,
        )
        self.assertEqual(daily_stopped.trades, 1)
        self.assertEqual(daily_stopped.skipped_entries, 1)
        self.assertAlmostEqual(daily_stopped.ending_equity or 0, 9_400)

        overall_stopped = _portfolio_metrics(
            (
                _PortfolioTrade(
                    "EURUSD",
                    BacktestTrade("SELL", 0, 10, -11, "stop"),
                ),
                _PortfolioTrade(
                    "GBPUSD",
                    BacktestTrade("BUY", 11, 20, 1, "target"),
                ),
            ),
            starting_equity=10_000,
            risk_percent=1,
            max_open_positions=3,
            daily_loss_percent=5,
            overall_loss_percent=10,
            unresolved=0,
        )
        self.assertEqual(overall_stopped.trades, 1)
        self.assertEqual(overall_stopped.skipped_entries, 1)

    def test_portfolio_validation_uses_common_period_and_all_symbols(self):
        daily, h4, h1, m30, m15, m5 = validation_bars()
        instruments = tuple(
            PortfolioInstrument(
                symbol=symbol,
                daily=daily,
                h4=h4,
                h1=h1,
                m30=m30,
                m15=m15,
                m5=m5,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
            )
            for symbol in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")
        )

        report = run_portfolio_validation(
            instruments,
            reward_risk=2,
            costs=BacktestCosts(
                commission_per_lot_round_turn=7,
                slippage_points_per_side=1,
                swap_long_per_lot_night=-2,
                swap_short_per_lot_night=-2,
            ),
            starting_equity=10_000,
            risk_percent=0.25,
            max_open_positions=3,
        )

        self.assertEqual(report.symbols, ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"))
        self.assertEqual(len(report.walk_forward_folds), 5)
        self.assertGreater(report.holdout.trades, 0)
        self.assertGreater(report.holdout.skipped_entries, 0)
        self.assertIsNotNone(report.holdout.ending_equity)
        self.assertIn("PORTFOLIO", format_portfolio_validation_report(report))
        self.assertIn("floating equity", report.warning)
        self.assertIn("independently", report.warning)

    def test_reports_chronological_holdout_folds_and_explicit_costs(self):
        daily, h4, h1, m30, m15, m5 = validation_bars()
        report = run_strategy_validation(
            "EURUSD",
            daily,
            h4,
            h1,
            m30,
            m15,
            m5,
            point=0.00001,
            tick_size=0.00001,
            tick_value=1,
            reward_risk=2,
            costs=BacktestCosts(
                commission_per_lot_round_turn=7,
                slippage_points_per_side=1,
                swap_long_per_lot_night=-2,
                swap_short_per_lot_night=-2,
            ),
        )
        no_cost_report = run_strategy_validation(
            "EURUSD",
            daily,
            h4,
            h1,
            m30,
            m15,
            m5,
            point=0.00001,
            tick_size=0.00001,
            tick_value=1,
            reward_risk=2,
            costs=BacktestCosts(),
        )
        self.assertGreater(report.train.trades, 0)
        self.assertGreater(report.holdout.trades, 0)
        self.assertEqual(len(report.walk_forward_folds), 5)
        self.assertIn("commission 7", report.cost_summary)
        self.assertIn("Out-of-sample results do not predict", report.warning)
        self.assertLess(report.holdout.net_r, no_cost_report.holdout.net_r)
        self.assertLess(report.train.end_time or 0, report.holdout.start_time or 0)

    def test_future_only_higher_timeframe_data_does_not_create_signals(self):
        daily, h4, h1, m30, m15, m5 = validation_bars()
        shifted_h1 = tuple(
            Candle(
                bar.timestamp + 10_000_000,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.spread_points,
            )
            for bar in h1
        )
        shifted_m15 = tuple(
            Candle(
                bar.timestamp + 10_000_000,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.spread_points,
            )
            for bar in m15
        )
        shifted_h4 = tuple(
            Candle(
                bar.timestamp + 10_000_000,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.spread_points,
            )
            for bar in h4
        )
        shifted_daily = tuple(
            Candle(
                bar.timestamp + 10_000_000,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.spread_points,
            )
            for bar in daily
        )
        shifted_m30 = tuple(
            Candle(
                bar.timestamp + 10_000_000,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.spread_points,
            )
            for bar in m30
        )
        report = run_strategy_validation(
            "EURUSD",
            shifted_daily,
            shifted_h4,
            shifted_h1,
            shifted_m30,
            shifted_m15,
            m5,
            point=0.00001,
            tick_size=0.00001,
            tick_value=1,
            reward_risk=2,
            costs=BacktestCosts(),
        )
        self.assertEqual(report.train.trades, 0)
        self.assertEqual(report.holdout.trades, 0)

    def test_same_bar_stop_and_target_uses_adverse_gapped_stop_fill(self):
        offset = 40 * 86400
        daily = tuple(
            Candle(
                index * 86400,
                1.1 + index * 0.001,
                1.11 + index * 0.001,
                1.09 + index * 0.001,
                1.1 + index * 0.001,
            )
            for index in range(50)
        )
        h4 = tuple(
            Candle(
                offset - (100 - index) * 4 * 3600,
                1.1 + index * 0.001,
                1.11 + index * 0.001,
                1.09 + index * 0.001,
                1.1 + index * 0.001,
            )
            for index in range(100)
        )
        h1 = tuple(
            Candle(
                offset - (100 - index) * 3600,
                1.1 + index * 0.001,
                1.11 + index * 0.001,
                1.09 + index * 0.001,
                1.1 + index * 0.001,
            )
            for index in range(100)
        )
        m15 = tuple(
            Candle(
                offset - (400 - index) * 900,
                1.1 + index * 0.001,
                1.11 + index * 0.001,
                1.09 + index * 0.001,
                1.1 + index * 0.001,
            )
            for index in range(400)
        )
        m30 = tuple(
            Candle(
                offset - (200 - index) * 1800,
                1.1 + index * 0.001,
                1.11 + index * 0.001,
                1.09 + index * 0.001,
                1.1 + index * 0.001,
            )
            for index in range(200)
        )
        m5 = [
            Candle(offset + index * 300, 1.1, 1.1001, 1.0999, 1.1, 1)
            for index in range(60)
        ]
        m5[42] = Candle(offset + 42 * 300, 1.0, 1.2, 0.9, 1.1, 1)

        def signal_at_index(
            _strategy_id: str,
            _daily_bias: str,
            _h4_bias: str,
            _h1_bias: str,
            _m30_bias: str,
            _m15_bias: str,
            _candles: Sequence[Candle],
            end: int,
            *,
            m5_closes: Sequence[float] | None = None,
        ) -> str | None:
            _ = m5_closes
            return "BUY" if end == 40 else None

        with mock.patch(
            "desk_backtest.strategy_signal",
            side_effect=signal_at_index,
        ):
            result = _simulate_window(
                daily,
                h4,
                h1,
                m30,
                m15,
                m5,
                start_index=30,
                end_index=59,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=2,
                costs=BacktestCosts(),
            )
        self.assertEqual(result.trades, 1)
        self.assertEqual(result.unresolved_at_end, 0)
        self.assertLess(result.net_r, -1.0)

    def test_validation_rejects_invalid_costs_and_unsorted_bars(self):
        daily, h4, h1, m30, m15, m5 = validation_bars()
        with self.assertRaises(ValueError):
            BacktestCosts(commission_per_lot_round_turn=-1).validate()
        with self.assertRaisesRegex(ValueError, "ordered"):
            run_strategy_validation(
                "EURUSD",
                daily,
                h4,
                h1,
                m30,
                m15,
                (m5[1], m5[0], *m5[2:]),
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=2,
                costs=BacktestCosts(),
            )


class DemoJournalTests(unittest.TestCase):
    def test_completed_positions_are_queued_and_path_reviews_persist(self):
        opened_at = 1_800_000_000
        entry = DemoDeal(
            ticket=901,
            timestamp=opened_at * 1000 + 123,
            symbol="EURUSD",
            side="BUY",
            entry="IN",
            volume=0.1,
            price=1.1,
            profit=0,
            commission=0,
            swap=0,
            fee=0,
            reason="EXPERT",
            position_id=700,
            order_ticket=900,
            account_login=77,
            account_server="Practice-A",
        )
        exit_deal = DemoDeal(
            ticket=902,
            timestamp=(opened_at + 10) * 1000 + 987,
            symbol="EURUSD",
            side="SELL",
            entry="OUT",
            volume=0.1,
            price=1.11,
            profit=10,
            commission=0,
            swap=0,
            fee=0,
            reason="TP",
            position_id=700,
            order_ticket=902,
            account_login=77,
            account_server="Practice-A",
        )
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            journal.record_trade_context(
                account_login=77,
                account_server="Practice-A",
                order_ticket=900,
                symbol="EURUSD",
                side="BUY",
                context={
                    "stop_distance": 0.1,
                    "tick_size": 0.01,
                    "tick_value": 10,
                },
            )
            journal.record_deals((entry, exit_deal), account_server="Practice-A")

            pending = journal.pending_path_reviews(
                account_login=77, account_server="Practice-A"
            )
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0].opened_at_msc, opened_at * 1000 + 123)
            self.assertEqual(
                pending[0].closed_at_msc,
                (opened_at + 10) * 1000 + 987,
            )
            self.assertAlmostEqual(pending[0].entry_price, 1.1)
            self.assertAlmostEqual(pending[0].risk_cash or 0, 10)
            self.assertEqual(journal.pending_path_reviews(
                    account_login=88, account_server="Practice-A"
                ),
                (),)

            metrics = analyze_trade_path(
                side="BUY",
                entry_price=1.1,
                stop_distance=0.1,
                opened_at_msc=opened_at * 1000 + 123,
                closed_at_msc=(opened_at + 10) * 1000 + 987,
                ticks=(
                    TradeTick(opened_at * 1000 + 123, 1.1, 1.1001),
                    TradeTick((opened_at + 10) * 1000 + 987, 1.21, 1.2101),
                ),
            )
            journal.record_path_review(
                account_login=77,
                account_server="Practice-A",
                position_id=700,
                metrics=metrics,
                actual_net_r=0.5,
            )

            self.assertEqual(
                journal.pending_path_reviews(
                    account_login=77, account_server="Practice-A"
                ),
                (),
            )
            trade = journal.learning_report(
                account_login=77, account_server="Practice-A"
            ).recent_trades[0]

        self.assertEqual(trade.path_status, "COMPLETE")
        self.assertEqual(trade.tick_count, 2)
        self.assertEqual(trade.actual_net_r, 0.5)
        self.assertEqual(json.loads(trade.alternatives_json)[0]["gross_r"], 1)

    def test_deals_are_persistent_and_deduplicated_by_ticket(self):
        deal = DemoDeal(
            ticket=42,
            timestamp=1_800_000_000_000,
            symbol="EURUSD",
            side="SELL",
            entry="OUT",
            volume=0.1,
            price=1.09,
            profit=12.0,
            commission=-1.0,
            swap=-0.5,
            fee=0,
            reason="CLIENT",
            position_id=7,
            account_login=77,
            account_server="Practice-A",
        )
        with tempfile.TemporaryDirectory() as temporary:
            journal_path = Path(temporary) / "journal.sqlite3"
            journal = DemoTradeJournal(journal_path)
            self.assertEqual(journal.record_deals((deal,), account_server="Practice-A"), 1)
            self.assertEqual(journal.record_deals((deal,), account_server="Practice-A"), 0)
            journal.record_decision(
                symbol="EURUSD",
                side="BUY",
                signal="BUY",
                challenge="BLOCKED",
                action="BLOCKED: event",
                details="High-impact event",
            )
            entries = journal.recent(10)
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0].pnl, 10.5)
            self.assertEqual(entries[0].kind, "deal")
            self.assertEqual(entries[1].kind, "decision")
            self.assertEqual(DemoTradeJournal(journal_path).recent(10), entries)

    def test_journal_win_rate_summary_groups_partial_exits_by_completed_position(self):
        deals = (
            DemoDeal(
                ticket=601,
                timestamp=1_800_000_000_000,
                symbol="EURUSD",
                side="BUY",
                entry="IN",
                volume=0.1,
                price=1.1,
                profit=0,
                commission=0,
                swap=0,
                fee=0,
                reason="EXPERT",
                position_id=701,
                account_login=77,
                account_server="Practice-A",
            ),
            DemoDeal(
                ticket=602,
                timestamp=1_800_000_060_000,
                symbol="EURUSD",
                side="SELL",
                entry="OUT",
                volume=0.04,
                price=1.11,
                profit=10,
                commission=0,
                swap=0,
                fee=0,
                reason="TP",
                position_id=701,
                account_login=77,
                account_server="Practice-A",
            ),
            DemoDeal(
                ticket=603,
                timestamp=1_800_000_120_000,
                symbol="EURUSD",
                side="SELL",
                entry="OUT",
                volume=0.06,
                price=1.09,
                profit=-9,
                commission=0,
                swap=0,
                fee=0,
                reason="CLIENT",
                position_id=701,
                account_login=77,
                account_server="Practice-A",
            ),
            DemoDeal(
                ticket=604,
                timestamp=1_800_000_180_000,
                symbol="GBPUSD",
                side="BUY",
                entry="IN",
                volume=0.1,
                price=1.2,
                profit=0,
                commission=0,
                swap=0,
                fee=0,
                reason="EXPERT",
                position_id=702,
                account_login=77,
                account_server="Practice-A",
            ),
        )
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            journal.record_deals(deals, account_server="Practice-A")
            summary = journal.summary(
                0, account_login=77, account_server="Practice-A"
            )

        self.assertEqual(summary.closed_deals, 2)
        self.assertEqual(summary.positive_deals, 1)
        self.assertEqual(summary.closed_positions, 1)
        self.assertEqual(summary.positive_positions, 1)

    def test_learning_links_completed_wins_and_losses_to_entry_context(self):
        entry_win = DemoDeal(
            ticket=101,
            timestamp=1_800_000_000_000,
            symbol="EURUSD",
            side="BUY",
            entry="IN",
            volume=0.1,
            price=1.1,
            profit=0,
            commission=-1,
            swap=0,
            fee=0,
            reason="EXPERT",
            position_id=700,
            order_ticket=900,
            account_login=77,
            account_server="Practice-A",
        )
        partial_exit = DemoDeal(
            ticket=102,
            timestamp=1_800_000_060_000,
            symbol="EURUSD",
            side="SELL",
            entry="OUT",
            volume=0.04,
            price=1.11,
            profit=4,
            commission=0,
            swap=0,
            fee=0,
            reason="TP",
            position_id=700,
            order_ticket=901,
            account_login=77,
            account_server="Practice-A",
        )
        final_exit = DemoDeal(
            ticket=103,
            timestamp=1_800_000_120_000,
            symbol="EURUSD",
            side="SELL",
            entry="OUT",
            volume=0.06,
            price=1.12,
            profit=6,
            commission=0,
            swap=0,
            fee=0,
            reason="TP",
            position_id=700,
            order_ticket=902,
            account_login=77,
            account_server="Practice-A",
        )
        entry_loss = DemoDeal(
            ticket=104,
            timestamp=1_800_000_180_000,
            symbol="GBPUSD",
            side="SELL",
            entry="IN",
            volume=0.1,
            price=1.25,
            profit=0,
            commission=0,
            swap=0,
            fee=0,
            reason="EXPERT",
            position_id=701,
            order_ticket=903,
            account_login=77,
            account_server="Practice-A",
        )
        exit_loss = DemoDeal(
            ticket=105,
            timestamp=1_800_000_240_000,
            symbol="GBPUSD",
            side="BUY",
            entry="OUT",
            volume=0.1,
            price=1.24,
            profit=-3,
            commission=0,
            swap=0,
            fee=0,
            reason="SL",
            position_id=701,
            order_ticket=904,
            account_login=77,
            account_server="Practice-A",
        )
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            journal.record_trade_context(
                account_login=77,
                account_server="Practice-A",
                order_ticket=900,
                symbol="EURUSD",
                side="BUY",
                context={
                    "rationale": "Higher timeframes aligned",
                    "timeframes": ["H4: UP", "H1: UP"],
                },
            )
            journal.record_trade_context(
                account_login=77,
                account_server="Practice-A",
                order_ticket=903,
                symbol="GBPUSD",
                side="SELL",
                context={"rationale": "Downtrend", "timeframes": ["H4: DOWN"]},
            )
            journal.record_deals(
                (entry_win, partial_exit, final_exit, entry_loss, exit_loss),
                account_server="Practice-A",
            )
            report = journal.learning_report(
                account_login=77, account_server="Practice-A"
            )

        self.assertEqual(report.completed_trades, 2)
        self.assertEqual((report.wins, report.losses, report.breakeven), (1, 1, 0))
        self.assertEqual(report.net_pnl, 6)
        win = next(trade for trade in report.recent_trades if trade.position_id == 700)
        self.assertEqual(win.net_pnl, 9)
        self.assertIn("Higher timeframes aligned", win.decision_context)
        self.assertEqual(win.exit_reasons, "TP")
        self.assertEqual(len(report.patterns), 2)

    def test_learning_migrates_legacy_position_ids_from_deal_details(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "journal.sqlite3"
            connection = sqlite3.connect(path)
            try:
                with connection:
                    connection.execute(
                        """
                        CREATE TABLE journal_events (
                            id INTEGER PRIMARY KEY,
                            timestamp INTEGER NOT NULL,
                            kind TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            side TEXT NOT NULL,
                            ticket INTEGER UNIQUE,
                            price REAL,
                            volume REAL,
                            pnl REAL,
                            signal TEXT NOT NULL,
                            challenge TEXT NOT NULL,
                            action TEXT NOT NULL,
                            details TEXT NOT NULL
                        )
                        """
                    )
                    connection.executemany(
                        """
                        INSERT INTO journal_events
                            (timestamp, kind, symbol, side, ticket, price, volume,
                             pnl, signal, challenge, action, details)
                        VALUES (?, 'deal', 'EURUSD', ?, ?, 1.1, 0.1, ?, '', '',
                                ?, ?)
                        """,
                        (
                            (1_800_000_000, "BUY", 201, 0, "MT5 deal IN", "Position 55; reason EXPERT; profit +0.00"),
                            (1_800_000_100, "SELL", 202, 5, "MT5 deal OUT", "Position 55; reason TP; profit +5.00"),
                        ),
                    )
            finally:
                connection.close()
            journal = DemoTradeJournal(path)
            with journal._connect() as migrated:
                legacy_rows = migrated.execute(
                    """SELECT timestamp, ticket, position_id, account_login, account_server, pnl
                       FROM journal_events WHERE kind = 'deal' ORDER BY ticket"""
                ).fetchall()
            report = journal.learning_report(
                account_login=77, account_server="Practice-A"
            )

        self.assertEqual(
            legacy_rows,
            [
                (1_800_000_000, 201, 55, -1, None, 0.0),
                (1_800_000_100, 202, 55, -1, None, 5.0),
            ],
        )
        self.assertEqual(report.completed_trades, 0)
        self.assertEqual(report.recent_trades, ())

    def test_learning_keeps_accounts_separate_when_mt5_ticket_numbers_overlap(self):
        deals = []
        for account_login, price_delta in ((77, 0.01), (88, -0.01)):
            deals.extend(
                (
                    DemoDeal(
                        ticket=301,
                        timestamp=1_800_000_000_000,
                        symbol="EURUSD",
                        side="BUY",
                        entry="IN",
                        volume=0.1,
                        price=1.1,
                        profit=0,
                        commission=0,
                        swap=0,
                        fee=0,
                        reason="EXPERT",
                        position_id=700,
                        order_ticket=900,
                        account_login=account_login,
                        account_server="Practice-A",
                    ),
                    DemoDeal(
                        ticket=302,
                        timestamp=1_800_000_060_000,
                        symbol="EURUSD",
                        side="SELL",
                        entry="OUT",
                        volume=0.1,
                        price=1.1 + price_delta,
                        profit=5 if account_login == 77 else -5,
                        commission=0,
                        swap=0,
                        fee=0,
                        reason="TP" if account_login == 77 else "SL",
                        position_id=700,
                        order_ticket=901,
                        account_login=account_login,
                        account_server="Practice-A",
                    ),
                )
            )
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            self.assertEqual(journal.record_deals(deals, account_server="Practice-A"), 4)
            self.assertEqual(journal.record_deals(deals, account_server="Practice-A"), 0)
            report_a = journal.learning_report(
                account_login=77, account_server="Practice-A"
            )
            report_b = journal.learning_report(
                account_login=88, account_server="Practice-A"
            )

        self.assertEqual(report_a.completed_trades, 1)
        self.assertEqual(report_b.completed_trades, 1)
        self.assertEqual(report_a.recent_trades[0].account_login, 77)
        self.assertEqual(report_b.recent_trades[0].account_login, 88)
        self.assertEqual(report_a.net_pnl, 5)
        self.assertEqual(report_b.net_pnl, -5)

    def test_daily_net_history_returns_utc_days_and_excludes_decisions(self):
        end_timestamp = 1_800_000_000
        end_of_day = end_timestamp // 86400 * 86400
        prior_deal = DemoDeal(
            ticket=51,
            timestamp=(end_of_day - 86400) * 1000,
            symbol="EURUSD",
            side="BUY",
            entry="OUT",
            volume=0.1,
            price=1.1,
            profit=8,
            commission=-1,
            swap=0,
            fee=0,
            reason="CLIENT",
            position_id=8,
            account_login=77,
            account_server="Practice-A",
        )
        current_deal = DemoDeal(
            ticket=52,
            timestamp=(end_of_day + 1) * 1000,
            symbol="EURUSD",
            side="SELL",
            entry="OUT",
            volume=0.1,
            price=1.1,
            profit=-4,
            commission=0,
            swap=0,
            fee=0,
            reason="CLIENT",
            position_id=9,
            account_login=77,
            account_server="Practice-A",
        )
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            journal.record_deals(
                (prior_deal, current_deal), account_server="Practice-A"
            )
            journal.record_decision(
                symbol="EURUSD",
                side="BUY",
                signal="BUY",
                challenge="BLOCKED",
                action="BLOCKED: test decision",
                details="Decision rows are not realized deal P/L.",
            )
            history = journal.daily_net_history(
                3,
                account_login=77,
                account_server="Practice-A",
                end_timestamp=end_timestamp,
            )

        self.assertEqual(
            history,
            (
                (end_of_day - 2 * 86400, 0.0),
                (end_of_day - 86400, 7.0),
                (end_of_day, -4.0),
            ),
        )

    def test_mt5_history_reader_preserves_spread_and_symbol_specs(self):
        info = SimpleNamespace(
            trade_tick_size=0.00001,
            trade_tick_value_loss=1.0,
            trade_tick_value=1.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=5,
            trade_stops_level=10,
            point=0.00001,
        )
        rate = {
            "time": 1_800_000_000,
            "open": 1.1,
            "high": 1.101,
            "low": 1.099,
            "close": 1.1,
            "spread": 12,
        }
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            shutdown=mock.Mock(),
            symbol_info=mock.Mock(return_value=info),
            symbol_select=mock.Mock(return_value=True),
            copy_rates_from_pos=mock.Mock(return_value=[rate]),
            TIMEFRAME_D1=6,
            TIMEFRAME_H1=1,
            TIMEFRAME_M15=2,
            TIMEFRAME_M5=3,
            TIMEFRAME_H4=4,
            TIMEFRAME_M30=5,
        )
        gateway = MT5DemoGateway()
        gateway._module = mock.Mock(return_value=mt5)
        pair = gateway.read_backtest_pair("EURUSD", count=1000)
        self.assertEqual(pair.point, 0.00001)
        self.assertEqual(pair.tick_value, 1.0)
        self.assertEqual(pair.candles_by_timeframe["M5"][0].spread_points, 12)
        self.assertEqual(mt5.copy_rates_from_pos.call_count, 6)
        mt5.shutdown.assert_called_once()

    def test_mt5_deal_history_is_demo_only_and_filters_the_desk_magic(self):
        owned = SimpleNamespace(
            ticket=42,
            time=1_800_000_000,
            time_msc=1_800_000_000_123,
            symbol="EURUSD",
            type=1,
            entry=1,
            volume=0.1,
            price=1.09,
            profit=12.0,
            commission=-1.0,
            swap=-0.5,
            fee=0,
            reason=3,
            position_id=7,
            order=101,
            magic=DESK_MAGIC,
        )
        external = SimpleNamespace(**{**vars(owned), "ticket": 43, "magic": 99})
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            shutdown=mock.Mock(),
            account_info=mock.Mock(
                return_value=SimpleNamespace(trade_mode=0, login=77, server="Broker-Demo")
            ),
            history_deals_get=mock.Mock(return_value=(owned, external)),
            ACCOUNT_TRADE_MODE_DEMO=0,
            DEAL_TYPE_BUY=0,
            DEAL_TYPE_SELL=1,
            DEAL_ENTRY_IN=0,
            DEAL_ENTRY_OUT=1,
            DEAL_ENTRY_INOUT=2,
            DEAL_ENTRY_OUT_BY=3,
        )
        gateway = MT5DemoGateway()
        gateway._module = mock.Mock(return_value=mt5)
        deals, status = gateway.read_demo_deals(
            expected_account_login=77,
            expected_server="Broker-Demo",
            expected_trade_mode=0,
        )
        self.assertEqual(len(deals), 1)
        self.assertEqual(deals[0].ticket, 42)
        self.assertEqual(deals[0].side, "SELL")
        self.assertEqual(deals[0].entry, "OUT")
        self.assertEqual(deals[0].order_ticket, 101)
        self.assertEqual(deals[0].account_login, 77)
        self.assertEqual(deals[0].timestamp, 1_800_000_000_123)
        self.assertIn("1 recent MT5 trade", status)
        self.assertNotIn("practice", status.lower())
        mt5.shutdown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
