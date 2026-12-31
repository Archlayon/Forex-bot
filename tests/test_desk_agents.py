import http.client
import json
import os
import tempfile
import time
import unittest
import urllib.error
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desk_agents import (
    Candle,
    ChallengeAgent,
    NewsItem,
    NewsResearchAgent,
    PairAnalysis,
    PairResearchAgent,
    calculate_volume,
    news_mentions_currency,
    session_for_timestamp,
)
from desk_backtest import BacktestCosts
from desk_journal import DemoTradeJournal, TradeMemoryReview
from desk_kill_switch import PortfolioKillSwitch
from desk_learning import TradeTick
from desk_runtime import (
    DailyLossGuard,
    DeskAgentCoordinator,
)
from desk_strategy import (
    BASELINE_STRATEGY,
    MEAN_REVERSION_STRATEGY,
    STRATEGY_CANDIDATES,
)
from local_llm_advisor import LocalLLMAdvisory, LocalLLMReviewer
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    DemoDeal,
    MT5DemoGateway,
    OrderReceipt,
    PairSnapshot,
    PositionSnapshot,
)
from strategy_selection import (
    StrategyCandidateScore,
    StrategyRecommendation,
    StrategySelectionStore,
)


def make_candles(closes):
    return tuple(
        Candle(index * 60, close, close + 0.3, close - 0.3, close)
        for index, close in enumerate(closes)
    )


def aligned_timeframes(closes):
    candles = make_candles(closes)
    return {
        "D1": candles,
        "H4": candles,
        "H1": candles,
        "M30": candles,
        "M15": candles,
        "M5": candles,
    }


class AvailableCalendar:
    def fetch(self):
        return [], "FinanceCalendar: 0 high-impact event(s)."


class AvailableNews:
    def fetch(self):
        return [
            NewsItem(
                int(time.time()),
                "Wire",
                "Forex markets update",
                "",
                "https://example.test",
            )
        ], "Finnhub: 1 Forex headline(s) retrieved."


def _synthetic_gateway_paths(test):
    """Bypass only the global stop in fully mocked gateway tests."""
    @wraps(test)
    def run(*args, **kwargs):
        with (
            mock.patch("desk_runtime.automatic_submission_stop", return_value=None),
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
        ):
            return test(*args, **kwargs)
    return run


class DeskAgentTests(unittest.TestCase):
    def test_portfolio_kill_switch_corrupt_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            path.write_text("{ not valid json", encoding="utf-8")
            switch = PortfolioKillSwitch(path)
            self.assertTrue(switch.is_stopped())

    def test_portfolio_kill_switch_journal_loss_streak_blocks(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = mock.MagicMock()
            journal.consecutive_losses.return_value = 5
            self.assertTrue(switch.is_stopped(journal, 77, "Broker-A"))
            self.assertTrue(switch.status.loss_stopped)

    def test_portfolio_kill_switch_journal_below_threshold_allows(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            journal = mock.MagicMock()
            journal.consecutive_losses.return_value = 2
            self.assertFalse(switch.is_stopped(journal, 77, "Broker-A"))

    def test_portfolio_kill_switch_reset_clears_latch(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "kill-switch.json"
            switch = PortfolioKillSwitch(path)
            switch.status.loss_stopped = True
            switch.save()
            self.assertTrue(switch.is_stopped())
            journal = mock.MagicMock()
            journal.loss_streak_watermark.return_value = {
                "account_login": 77,
                "account_server": "Broker-A",
                "journal_id": "unit-test-journal",
                "event_id": 0,
                "reset_at_msc": time.time_ns() // 1_000_000,
            }
            journal.consecutive_losses_after.return_value = 0
            switch.reset(journal, 77, "Broker-A")
            self.assertFalse(switch.is_stopped(journal, 77, "Broker-A"))
            self.assertTrue(switch.is_stopped())

    def test_pair_agent_waits_for_enough_completed_candles(self):
        report = PairResearchAgent().analyze("EURUSD", [])
        self.assertEqual(report.signal, "WAIT")
        self.assertIsNone(report.stop_distance)

    def test_pair_agent_reports_sma_crossover(self):
        closes = [100.0] * 45 + [101.0]
        timeframes = aligned_timeframes(closes)
        report = PairResearchAgent().analyze(
            "EURUSD",
            timeframes["M5"],
            daily_candles=timeframes["D1"],
            h1_candles=timeframes["H1"],
            m15_candles=timeframes["M15"],
            m30_candles=timeframes["M30"],
            m5_candles=timeframes["M5"],
            h4_candles=timeframes["H4"],
            server_now=200000,
        )
        self.assertEqual(report.signal, "BUY")
        self.assertGreater(report.stop_distance or 0, 0)
        self.assertIn(report.session, {"Asia", "London", "New York", "Rollover"})
        self.assertAlmostEqual(report.confluence_score or 0, 1.0)
        self.assertEqual(
            report.timeframe_status,
            (
                "D1: UP macro regime",
                "H4: UP regime",
                "H1: UP direction",
                "M30: UP confirmation",
                "M15: UP confirmation",
                "M5: UP crossover",
            ),
        )

    def test_pair_agent_mirrors_the_multi_timeframe_signal_for_shorts(self):
        timeframes = aligned_timeframes([100.0] * 45 + [99.0])
        report = PairResearchAgent().analyze(
            "EURUSD",
            timeframes["M5"],
            daily_candles=timeframes["D1"],
            h1_candles=timeframes["H1"],
            m15_candles=timeframes["M15"],
            m30_candles=timeframes["M30"],
            m5_candles=timeframes["M5"],
            h4_candles=timeframes["H4"],
            server_now=200000,
        )
        self.assertEqual(report.signal, "SELL")
        self.assertIn("downward", report.reason)

    def test_pair_agent_evaluates_confluence_without_timeframe_alignment(self):
        h1 = make_candles([100.0] * 45 + [101.0])
        m15 = make_candles([100.0] * 45 + [99.0])
        m5 = make_candles([100.0] * 45 + [101.0])
        report = PairResearchAgent().analyze(
            "EURUSD",
            m5,
            daily_candles=h1,
            h1_candles=h1,
            m15_candles=m15,
            m30_candles=m15,
            m5_candles=m5,
            h4_candles=h1,
            server_now=200000,
        )
        self.assertEqual(report.signal, "WAIT")
        self.assertIn("no aligned multi-timeframe entry signal", report.reason.lower())

    def test_pair_agents_are_separate_instances_per_symbol(self):
        with tempfile.TemporaryDirectory() as temporary:
            coordinator = DeskAgentCoordinator(
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
            )
        self.assertEqual(set(coordinator.pair_agents), {"EURUSD", "GBPUSD", "USDJPY", "XAUUSD"})
        self.assertEqual(len({id(agent) for agent in coordinator.pair_agents.values()}), 4)

    def test_challenger_blocks_when_news_is_missing(self):
        analysis = PairAnalysis(
            "EURUSD", "BUY", 1.1, 1.11, 1.10, 55, 0.01, 0.015, "London", "cross",
            ("H1: UP trend", "M15: UP confirmation", "M5: UP crossover"),
        )
        result = ChallengeAgent().review(
            analysis, 0.0001, [], news_available=False
        )
        self.assertFalse(result.approved)
        self.assertIn("News feed is unavailable", " ".join(result.reasons))

    def test_challenger_blocks_spread_outlier_and_macro_news(self):
        analysis = PairAnalysis(
            "EURUSD", "BUY", 1.1, 1.11, 1.10, 55, 0.01, 0.015, "London", "cross",
            ("H1: UP trend", "M15: UP confirmation", "M5: UP crossover"),
        )
        now = 1_800_000_000
        news = [
            NewsItem(now, "Source", "EUR central bank rate outlook", "", "https://example.test")
        ]
        result = ChallengeAgent(local_llm_reviewer=LocalLLMReviewer(enabled=True)).review(
            analysis,
            0.002,
            news,
            news_available=True,
            calendar_available=True,
            current_time=now,
        )
        self.assertFalse(result.approved)
        self.assertTrue(any("Spread exceeds" in reason for reason in result.reasons))
        self.assertTrue(any("news" in reason.lower() for reason in result.reasons))

    def test_challenger_uses_strategy_specific_confirmation_for_range_entries(self):
        mean_reversion = PairAnalysis(
            "EURUSD",
            "BUY",
            1.1,
            1.09,
            1.10,
            31,
            0.01,
            0.015,
            "London",
            "RSI reversal",
            strategy_id=MEAN_REVERSION_STRATEGY,
        )
        challenger = ChallengeAgent(local_llm_reviewer=LocalLLMReviewer(enabled=True))
        result = challenger.review(
            mean_reversion,
            0.0001,
            [],
            news_available=True,
            calendar_available=True,
        )
        self.assertTrue(result.approved)
        self.assertIn("Range RSI mean reversion signal", " ".join(result.reasons))

        baseline = PairAnalysis(
            "EURUSD",
            "BUY",
            1.1,
            1.09,
            1.10,
            31,
            0.01,
            0.015,
            "London",
            "SMA signal",
        )
        blocked = challenger.review(
            baseline,
            0.0001,
            [],
            news_available=True,
            calendar_available=True,
        )
        self.assertFalse(blocked.approved)
        self.assertIn(
            "H1 SMA trend does not confirm",
            " ".join(blocked.reasons),
        )

    def test_news_agent_requires_a_local_token(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            items, status = NewsResearchAgent().fetch()
        self.assertEqual(items, [])
        self.assertIn("FINNHUB_API_KEY", status)

    def test_news_agent_parses_headlines_without_logging_the_token(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                _ = args
                return False

            def read(self):
                return json.dumps(
                    [
                        {
                            "datetime": 1_800_000_000,
                            "source": "Wire",
                            "headline": "Markets review",
                            "summary": "FX update",
                            "url": "https://example.test/news",
                        }
                    ]
                ).encode()

        with (
            mock.patch.dict(os.environ, {"FINNHUB_API_KEY": "test-token"}),
            mock.patch("urllib.request.urlopen", return_value=Response()) as opener,
        ):
            items, status = NewsResearchAgent().fetch()
        self.assertEqual(items[0].source, "Wire")
        self.assertIn("1 Forex headline", status)
        self.assertNotIn("test-token", status)
        self.assertIn("token=test-token", opener.call_args.args[0].full_url)

    def test_finnhub_auth_error_is_clear_and_does_not_expose_the_key(self):
        token = "private-test-token"
        error = urllib.error.HTTPError(
            f"https://finnhub.io/api/v1/news?token={token}",
            401,
            "Unauthorized",
            http.client.HTTPMessage(),
            None,
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            items, status = NewsResearchAgent(cache_seconds=0).fetch(api_key=token)
        self.assertEqual(items, [])
        self.assertIn("API key was rejected (HTTP 401)", status)
        self.assertNotIn(token, status)

    def test_dynamic_volume_is_bounded_by_risk_and_broker_step(self):
        volume, note = calculate_volume(
            equity=10_000,
            risk_percent=0.25,
            stop_distance=0.01,
            tick_size=0.0001,
            tick_value=10,
            volume_min=0.01,
            volume_max=10,
            volume_step=0.01,
        )
        self.assertEqual(volume, 0.02)
        self.assertIn("20.00", note)

    def test_dynamic_volume_fails_if_minimum_lot_exceeds_risk_budget(self):
        volume, note = calculate_volume(
            equity=100,
            risk_percent=0.1,
            stop_distance=0.1,
            tick_size=0.0001,
            tick_value=10,
            volume_min=0.01,
            volume_max=10,
            volume_step=0.01,
        )
        self.assertIsNone(volume)
        self.assertIn("below", note)

    @_synthetic_gateway_paths
    def test_demo_trade_gate_rejects_real_account_before_order_send(self):
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(return_value=SimpleNamespace(trade_mode=2, login=77, server="Broker-Live")),
            ACCOUNT_TRADE_MODE_DEMO=0,
            shutdown=mock.Mock(),
            order_send=mock.Mock(),
        )
        pair = PairSnapshot(
            "EURUSD", "EURUSD", (), 1.0, 1.1, 0.1, 0.0001, 10.0,
            0.01, 10.0, 0.01, 5, 0.0, (),
        )
        analysis = PairAnalysis(
            "EURUSD", "BUY", 1.1, 1.11, 1.10, 55, 0.01, 0.015, "London", "cross",
            ("H1: UP trend", "M15: UP confirmation", "M5: UP crossover"),
        )
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = gateway.place_demo_buy(
                pair, analysis, risk_percent=0.25, reward_risk=2
            )
        self.assertIn("not authorized for order submission", result)
        mt5.order_send.assert_not_called()
        mt5.shutdown.assert_called_once()

    def test_runtime_source_stop_blocks_even_authorized_real_account_orders(self):
        class RealGateway:
            def __init__(self):
                candles = make_candles([100.0] * 45 + [101.0])
                self.pair = PairSnapshot(
                    "EURUSD",
                    "EURUSD",
                    candles,
                    100.0,
                    100.0001,
                    0.0001,
                    0.0001,
                    10.0,
                    0.01,
                    10.0,
                    0.01,
                    5,
                    0.0,
                    (),
                    candles_by_timeframe={
                        "D1": candles,
                        "H4": candles,
                        "H1": candles,
                        "M30": candles,
                        "M15": candles,
                        "M5": candles,
                    },
                    server_time=int(time.time()),
                )
                self.place_calls = []

            def read_snapshot(self, symbols):
                _ = symbols
                return BrokerSnapshot(AccountSnapshot(10_000, 10_000, 2, "USD", 77, server="Broker-Demo", free_margin=8_000), (self.pair,))

            def calculate_demo_volume(self, pair, equity, risk_percent, stop_distance):
                _ = pair, equity, risk_percent, stop_distance
                return 0.01, "risk sized"

            def place_demo_buy(self, pair, analysis, *, risk_percent, reward_risk, **identity):
                self.place_calls.append(("BUY", (pair, analysis), {
                    "risk_percent": risk_percent,
                    "reward_risk": reward_risk,
                }))
                return OrderReceipt("LIVE BUY accepted", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def place_demo_sell(self, pair, analysis, *, risk_percent, reward_risk, **identity):
                self.place_calls.append(("SELL", (pair, analysis), {
                    "risk_percent": risk_percent,
                    "reward_risk": reward_risk,
                }))
                return OrderReceipt("LIVE SELL accepted", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def place_live_buy(
                self,
                pair,
                analysis,
                *,
                risk_percent,
                reward_risk,
                live_authorized,
                expected_account_login,
                expected_server,
                expected_trade_mode,
            ):
                self.place_calls.append(("BUY", (pair, analysis), {
                    "risk_percent": risk_percent,
                    "reward_risk": reward_risk,
                    "allow_live_orders": live_authorized,
                    "expected_account_login": expected_account_login,
                    "expected_server": expected_server,
                    "expected_trade_mode": expected_trade_mode,
                }))
                return OrderReceipt("LIVE BUY accepted", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def place_live_sell(
                self,
                pair,
                analysis,
                *,
                risk_percent,
                reward_risk,
                live_authorized,
                expected_account_login,
                expected_server,
                expected_trade_mode,
            ):
                self.place_calls.append(("SELL", (pair, analysis), {
                    "risk_percent": risk_percent,
                    "reward_risk": reward_risk,
                    "allow_live_orders": live_authorized,
                    "expected_account_login": expected_account_login,
                    "expected_server": expected_server,
                    "expected_trade_mode": expected_trade_mode,
                }))
                return OrderReceipt("LIVE SELL accepted", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def close_demo_position(self, ticket: int, symbol: str, **identity) -> str:
                _ = ticket, symbol, identity
                return "closed"

            def close_live_position(
                self, ticket, symbol, *, live_authorized, expected_account_login,
                expected_server, expected_trade_mode
            ):
                _ = ticket, symbol, live_authorized, expected_account_login
                _ = expected_server, expected_trade_mode
                return "closed"
        class AvailableNews:
            def fetch(self):
                return [
                    NewsItem(int(time.time()), "Wire", "Market update", "", "https://example.test")
                ], "Finnhub: 1 Forex headline(s) retrieved."

        with tempfile.TemporaryDirectory() as temporary:
            gateway = RealGateway()
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=AvailableNews(),
                calendar_agent=AvailableCalendar(),
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
                strategy_selection_path=Path(temporary) / "strategies.json",
                news_gate_mode="off",
                local_llm_trader=None,
            )
            scores = tuple(
                StrategyCandidateScore(
                    strategy_id=strategy_id,
                    trades=50,
                    positive_folds=5 if strategy_id == BASELINE_STRATEGY else 0,
                    nonempty_folds=5,
                    net_r=5.0 if strategy_id == BASELINE_STRATEGY else -5.0,
                    expectancy_r=0.1 if strategy_id == BASELINE_STRATEGY else -0.1,
                    max_drawdown_r=1.0,
                    holdout_trades=10,
                    holdout_net_r=1.0,
                    realized_trades=0,
                    realized_net_r=0.0,
                    rank_score=0.1 if strategy_id == BASELINE_STRATEGY else None,
                    eligible=strategy_id == BASELINE_STRATEGY,
                    reason="test evidence",
                )
                for strategy_id in STRATEGY_CANDIDATES
            )
            selection = StrategySelectionStore(Path(temporary) / "strategies.json")
            selection.record_evaluation(
                "EURUSD",
                int(time.time()) - 300,
                StrategyRecommendation(scores, BASELINE_STRATEGY, "test recommendation"),
                account_login=77,
            )
            selection.approve_live("EURUSD", BASELINE_STRATEGY, 77)
            blocked = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=5,
                max_overall_loss_percent=10,
            )
            self.assertIn("unconditional source-code safety stop", blocked.bot_status)
            self.assertEqual(gateway.place_calls, [])

            authorized = coordinator.run_cycle(
                auto_demo_enabled=True,
                allow_live_orders=True,
                expected_account_login=77,
                expected_trade_mode=2,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=5,
                max_overall_loss_percent=10,
            )
            self.assertIn("unconditional source-code safety stop", authorized.bot_status)
            self.assertEqual(gateway.place_calls, [])
            gateway.place_calls.clear()
            changed_account = coordinator.run_cycle(
                auto_demo_enabled=True,
                allow_live_orders=True,
                expected_account_login=78,
                expected_trade_mode=2,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=5,
                max_overall_loss_percent=10,
            )
            self.assertIn("unconditional source-code safety stop", changed_account.bot_status)
            self.assertEqual(gateway.place_calls, [])

    @_synthetic_gateway_paths
    def test_demo_order_uses_fresh_account_and_symbol_specs_for_dynamic_volume(self):
        symbol_info = SimpleNamespace(
            trade_tick_size=0.01,
            trade_tick_value_loss=10.0,
            trade_tick_value=10.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=2,
            trade_stops_level=1,
            point=0.01,
            trade_exemode=2,
            filling_mode=2,
        )
        order_request = {}
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(return_value=SimpleNamespace(trade_mode=0, equity=5_000, login=77, server="Broker-Demo")),
            ACCOUNT_TRADE_MODE_DEMO=0,
            symbol_info=mock.Mock(return_value=symbol_info),
            symbol_info_tick=mock.Mock(
                return_value=SimpleNamespace(
                    ask=100.0,
                    bid=99.99,
                    time=int(time.time()),
                )
            ),
            symbol_select=mock.Mock(return_value=True),
            positions_get=mock.Mock(return_value=()),
            TRADE_ACTION_DEAL=1,
            ORDER_TYPE_BUY=0,
            ORDER_TYPE_SELL=1,
            ORDER_TIME_GTC=0,
            ORDER_FILLING_IOC=1,
            ORDER_FILLING_FOK=0,
            ORDER_FILLING_RETURN=2,
            SYMBOL_FILLING_FOK=1,
            SYMBOL_FILLING_IOC=2,
            SYMBOL_TRADE_EXECUTION_MARKET=2,
            SYMBOL_TRADE_EXECUTION_REQUEST=0,
            SYMBOL_TRADE_EXECUTION_INSTANT=1,
            SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
            TRADE_RETCODE_DONE=10009,
            order_check=mock.Mock(return_value=SimpleNamespace(retcode=0, comment="Done")),
            order_send=mock.Mock(
                side_effect=lambda request: (
                    order_request.update(request)
                    or SimpleNamespace(retcode=10009, order=7, deal=9, volume=request["volume"], comment="Done")
                )
            ),
            shutdown=mock.Mock(),
            last_error=mock.Mock(return_value=(0, "ok")),
        )
        pair = PairSnapshot(
            "EURUSD", "EURUSD", (), 1.0, 1.1, 0.1, 0.0001, 1.0,
            0.01, 10.0, 0.01, 5, 0.0, (),
        )
        analysis = PairAnalysis(
            "EURUSD", "BUY", 1.1, 1.11, 1.10, 55, 0.01, 0.1, "London", "cross",
            ("H1: UP trend", "M15: UP confirmation", "M5: UP crossover"),
        )
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = gateway.place_demo_buy(
                pair, analysis, risk_percent=0.25, reward_risk=2
            )
        self.assertIn("BUY EURUSD filled", result)
        self.assertNotIn("PRACTICE", result)
        self.assertEqual(order_request["volume"], 0.12)
        self.assertEqual(order_request["sl"], 99.9)
        self.assertEqual(order_request["tp"], 100.2)
        mt5.order_check.assert_called_once()
        mt5.account_info.return_value = SimpleNamespace(
            trade_mode=2,
            equity=5_000,
            login=77,
            server="Broker-Live",
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            live_result = gateway.place_live_buy(
                pair,
                analysis,
                risk_percent=0.25,
                reward_risk=2,
                live_authorized=True,
                expected_account_login=77,
                expected_server="Broker-Live",
                expected_trade_mode=2,
            )
        self.assertIn("BUY EURUSD filled", live_result)
        self.assertEqual(mt5.order_send.call_count, 2)

        mt5.account_info.return_value.login = 78
        with mock.patch.object(gateway, "_module", return_value=mt5):
            changed_account_result = gateway.place_live_buy(
                pair,
                analysis,
                risk_percent=0.25,
                reward_risk=2,
                live_authorized=True,
                expected_account_login=77,
                expected_server="Broker-Live",
                expected_trade_mode=2,
            )
        self.assertIn("account changed", changed_account_result)
        self.assertEqual(mt5.order_send.call_count, 2)
        self.assertEqual(mt5.shutdown.call_count, 3)

    @_synthetic_gateway_paths
    def test_demo_sell_uses_bid_and_places_inverse_atr_stop_and_target(self):
        symbol_info = SimpleNamespace(
            trade_tick_size=0.01,
            trade_tick_value_loss=10.0,
            trade_tick_value=10.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=2,
            trade_stops_level=1,
            point=0.01,
            trade_exemode=2,
            filling_mode=2,
        )
        order_request = {}
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(return_value=SimpleNamespace(trade_mode=0, equity=5_000, login=77, server="Broker-Demo")),
            ACCOUNT_TRADE_MODE_DEMO=0,
            symbol_info=mock.Mock(return_value=symbol_info),
            symbol_info_tick=mock.Mock(
                return_value=SimpleNamespace(ask=100.01, bid=100.0, time=int(time.time()))
            ),
            symbol_select=mock.Mock(return_value=True),
            positions_get=mock.Mock(return_value=()),
            TRADE_ACTION_DEAL=1,
            ORDER_TYPE_BUY=0,
            ORDER_TYPE_SELL=1,
            ORDER_TIME_GTC=0,
            ORDER_FILLING_IOC=1,
            ORDER_FILLING_FOK=0,
            ORDER_FILLING_RETURN=2,
            SYMBOL_FILLING_FOK=1,
            SYMBOL_FILLING_IOC=2,
            SYMBOL_TRADE_EXECUTION_MARKET=2,
            SYMBOL_TRADE_EXECUTION_REQUEST=0,
            SYMBOL_TRADE_EXECUTION_INSTANT=1,
            SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
            TRADE_RETCODE_DONE=10009,
            order_check=mock.Mock(return_value=SimpleNamespace(retcode=0, comment="Done")),
            order_send=mock.Mock(
                side_effect=lambda request: (
                    order_request.update(request)
                    or SimpleNamespace(retcode=10009, order=8, deal=9, volume=request["volume"], comment="Done")
                )
            ),
            shutdown=mock.Mock(),
            last_error=mock.Mock(return_value=(0, "ok")),
        )
        pair = PairSnapshot(
            "EURUSD", "EURUSD", (), 100.0, 100.01, 0.01,
            0.01, 10.0, 0.01, 10.0, 0.01, 2, 0.01, (),
        )
        analysis = PairAnalysis(
            "EURUSD",
            "SELL",
            100.0,
            1.09,
            1.10,
            45,
            0.01,
            0.1,
            "London",
            "aligned short",
            ("H1: DOWN trend", "M15: DOWN confirmation", "M5: DOWN crossover"),
        )
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = gateway.place_demo_sell(
                pair, analysis, risk_percent=0.25, reward_risk=2
            )
        self.assertIn("SELL EURUSD filled", result)
        self.assertNotIn("PRACTICE", result)
        self.assertEqual(order_request["type"], mt5.ORDER_TYPE_SELL)
        self.assertEqual(order_request["price"], 100.0)
        self.assertEqual(order_request["sl"], 100.1)
        self.assertEqual(order_request["tp"], 99.8)

    @_synthetic_gateway_paths
    def test_identity_bound_demo_close_rejects_account_reconnect_mismatches(self):
        gateway = MT5DemoGateway()
        for identity in (
            SimpleNamespace(trade_mode=0, login=88, server="Practice-A"),
            SimpleNamespace(trade_mode=0, login=77, server="Practice-B"),
            SimpleNamespace(trade_mode=2, login=77, server="Practice-A"),
        ):
            with self.subTest(identity=identity):
                mt5 = SimpleNamespace(
                    initialize=mock.Mock(return_value=True),
                    account_info=mock.Mock(return_value=identity),
                    ACCOUNT_TRADE_MODE_DEMO=0,
                    ACCOUNT_TRADE_MODE_REAL=2,
                    positions_get=mock.Mock(return_value=[]),
                    shutdown=mock.Mock(),
                    order_send=mock.Mock(),
                )
                with mock.patch.object(gateway, "_module", return_value=mt5):
                    result = gateway.close_demo_position(
                        123,
                        "EURUSD",
                        expected_account_login=77,
                        expected_server="Practice-A",
                        required_trade_mode=0,
                    )
                self.assertIn("BLOCKED", result)
                mt5.positions_get.assert_not_called()
                mt5.order_send.assert_not_called()
                mt5.shutdown.assert_called_once()

    @_synthetic_gateway_paths
    def test_identity_bound_demo_close_fails_when_positions_unverified(self):
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(
                return_value=SimpleNamespace(trade_mode=0, login=77, server="Practice-A")
            ),
            ACCOUNT_TRADE_MODE_DEMO=0,
            positions_get=mock.Mock(return_value=None),
            shutdown=mock.Mock(),
            order_send=mock.Mock(),
        )
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = gateway.close_demo_position(
                123,
                "EURUSD",
                expected_account_login=77,
                expected_server="Practice-A",
                required_trade_mode=0,
            )
        self.assertIn("could not verify the position state", result)
        mt5.order_send.assert_not_called()
        mt5.shutdown.assert_called_once()

    @_synthetic_gateway_paths
    def test_demo_close_gate_does_not_close_manual_positions(self):
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(
                return_value=SimpleNamespace(trade_mode=0, login=77, server="Practice-A")
            ),
            ACCOUNT_TRADE_MODE_DEMO=0,
            positions_get=mock.Mock(return_value=[SimpleNamespace(
                magic=999, ticket=123, symbol="EURUSD", type=0, volume=0.01
            )]),
            shutdown=mock.Mock(),
            order_send=mock.Mock(),
        )
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = gateway.close_demo_position(
                123, "EURUSD", expected_account_login=77,
                expected_server="Practice-A", required_trade_mode=0,
            )
        self.assertIn("not opened by this desk", result)
        mt5.order_send.assert_not_called()
        mt5.shutdown.assert_called_once()

    @_synthetic_gateway_paths
    def test_close_revalidates_account_and_exact_position_after_precheck(self):
        gateway = MT5DemoGateway()
        original_account = SimpleNamespace(
            trade_mode=0, login=77, server="Practice-A"
        )
        swapped_account = SimpleNamespace(
            trade_mode=0, login=88, server="Practice-A"
        )
        original_position = SimpleNamespace(
            magic=DESK_MAGIC, ticket=123, symbol="EURUSD", type=0, volume=0.01
        )
        replacement_position = SimpleNamespace(
            magic=DESK_MAGIC, ticket=123, symbol="EURUSD", type=0, volume=0.02
        )

        for account_swap, position_swap in ((True, False), (False, True)):
            with self.subTest(account_swap=account_swap, position_swap=position_swap):
                mt5 = SimpleNamespace(
                    initialize=mock.Mock(return_value=True),
                    account_info=mock.Mock(
                        side_effect=[
                            original_account,
                            swapped_account if account_swap else original_account,
                        ]
                    ),
                    positions_get=mock.Mock(
                        side_effect=[
                            [original_position],
                            [replacement_position if position_swap else original_position],
                        ]
                    ),
                    POSITION_TYPE_BUY=0,
                    POSITION_TYPE_SELL=1,
                    TRADE_ACTION_DEAL=1,
                    ORDER_TYPE_SELL=1,
                    ORDER_TYPE_BUY=0,
                    ORDER_TIME_GTC=0,
                    ORDER_FILLING_IOC=1,
            ORDER_FILLING_FOK=0,
            ORDER_FILLING_RETURN=2,
            SYMBOL_FILLING_FOK=1,
            SYMBOL_FILLING_IOC=2,
            SYMBOL_TRADE_EXECUTION_MARKET=2,
            SYMBOL_TRADE_EXECUTION_REQUEST=0,
            SYMBOL_TRADE_EXECUTION_INSTANT=1,
            SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
                    symbol_info=mock.Mock(return_value=SimpleNamespace(trade_exemode=2, filling_mode=2)),
                    symbol_info_tick=mock.Mock(
                        return_value=SimpleNamespace(
                            bid=1.1, ask=1.1001, time=int(time.time())
                        )
                    ),
                    order_check=mock.Mock(
                        return_value=SimpleNamespace(retcode=0, comment="Done")
                    ),
                    order_send=mock.Mock(),
                    shutdown=mock.Mock(),
                )
                with mock.patch.object(gateway, "_module", return_value=mt5):
                    result = gateway.close_demo_position(
                        123,
                        "EURUSD",
                        expected_account_login=77,
                        expected_server="Practice-A",
                        required_trade_mode=0,
                    )
                self.assertIn("BLOCKED", result)
                mt5.order_check.assert_called_once()
                mt5.order_send.assert_not_called()
                mt5.shutdown.assert_called_once()

    @_synthetic_gateway_paths
    def test_live_close_requires_authorization_and_targets_desk_position(self):
        order_request = {}
        position = SimpleNamespace(
            magic=DESK_MAGIC,
            ticket=123,
            symbol="EURUSD",
            type=0,
            volume=0.01,
        )
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(
                return_value=SimpleNamespace(
                    trade_mode=2, login=77, server="Live-A"
                )
            ),
            ACCOUNT_TRADE_MODE_DEMO=0,
            ACCOUNT_TRADE_MODE_REAL=2,
            positions_get=mock.Mock(side_effect=lambda **kwargs: [] if order_request else [position]),
            POSITION_TYPE_BUY=0,
            POSITION_TYPE_SELL=1,
            symbol_info=mock.Mock(return_value=SimpleNamespace(trade_exemode=2, filling_mode=2)),
            symbol_info_tick=mock.Mock(
                return_value=SimpleNamespace(
                    bid=1.1,
                    ask=1.1001,
                    time=int(time.time()),
                )
            ),
            TRADE_ACTION_DEAL=1,
            ORDER_TYPE_SELL=1,
            ORDER_TYPE_BUY=0,
            ORDER_TIME_GTC=0,
            ORDER_FILLING_IOC=1,
            ORDER_FILLING_FOK=0,
            ORDER_FILLING_RETURN=2,
            SYMBOL_FILLING_FOK=1,
            SYMBOL_FILLING_IOC=2,
            SYMBOL_TRADE_EXECUTION_MARKET=2,
            SYMBOL_TRADE_EXECUTION_REQUEST=0,
            SYMBOL_TRADE_EXECUTION_INSTANT=1,
            SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
            TRADE_RETCODE_DONE=10009,
            order_check=mock.Mock(return_value=SimpleNamespace(retcode=0, comment="Done")),
            order_send=mock.Mock(
                side_effect=lambda request: (
                    order_request.update(request)
                    or SimpleNamespace(retcode=10009, volume=request["volume"], comment="Done")
                )
            ),
            shutdown=mock.Mock(),
            last_error=mock.Mock(return_value=(0, "ok")),
        )
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            unauthorized = gateway.close_live_position(
                123,
                "EURUSD",
                live_authorized=False,
                expected_account_login=77,
                expected_server="Live-A",
                expected_trade_mode=2,
            )
        self.assertIn("not authorized", unauthorized)
        mt5.order_send.assert_not_called()

        with mock.patch.object(gateway, "_module", return_value=mt5):
            result = gateway.close_live_position(
                123,
                "EURUSD",
                live_authorized=True,
                expected_account_login=77,
                expected_server="Live-A",
                expected_trade_mode=2,
            )
        self.assertEqual(result, "Position 123 closed.")
        self.assertEqual(order_request["position"], 123)
        self.assertEqual(order_request["type"], mt5.ORDER_TYPE_SELL)
        mt5.order_send.assert_called_once()

    def test_mt5_snapshot_reads_closed_bars_for_h1_m15_and_m5(self):
        symbol_info = SimpleNamespace(
            trade_tick_size=0.01,
            trade_tick_value_loss=10.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=2,
            trade_stops_level=1,
            point=0.01,
            trade_exemode=2,
            filling_mode=2,
        )
        history = [
            {"time": index * 60, "open": 100.0, "high": 100.3, "low": 99.7, "close": 100.0}
            for index in range(31)
        ]
        mt5 = SimpleNamespace(
            TIMEFRAME_D1=1440,
            TIMEFRAME_H4=240,
            TIMEFRAME_H1=60,
            TIMEFRAME_M30=30,
            TIMEFRAME_M15=15,
            TIMEFRAME_M5=5,
            POSITION_TYPE_BUY=0,
            symbol_info=mock.Mock(return_value=symbol_info),
            symbol_select=mock.Mock(return_value=True),
            symbol_info_tick=mock.Mock(
                return_value=SimpleNamespace(bid=99.99, ask=100.0, time=int(time.time()), time_msc=int(time.time() * 1000))
            ),
            copy_rates_from_pos=mock.Mock(return_value=history),
            positions_get=mock.Mock(return_value=()),
        )
        pair = MT5DemoGateway()._read_pair(mt5, "EURUSD")
        self.assertEqual(
            set(pair.candles_by_timeframe),
            {"D1", "H4", "H1", "M30", "M15", "M5"},
        )
        self.assertIsNone(pair.error)
        self.assertEqual(
            {
                (call.args[1], call.args[2])
                for call in mt5.copy_rates_from_pos.call_args_list
            },
            {(240, 1), (1440, 1), (60, 1), (30, 1), (15, 1), (5, 1)},
        )

    def test_mt5_tick_history_is_bounded_and_checks_account_identity(self):
        opened_at = 1_800_000_000
        opened_at_msc = opened_at * 1000
        tick_rows = (
            {"time_msc": opened_at_msc, "bid": 1.1, "ask": 1.1001},
            {
                "time_msc": opened_at_msc + 10_000,
                "bid": 1.11,
                "ask": 1.1101,
            },
        )
        mt5 = SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(return_value=SimpleNamespace(login=77)),
            symbol_info=mock.Mock(return_value=SimpleNamespace()),
            symbol_select=mock.Mock(return_value=True),
            copy_ticks_range=mock.Mock(return_value=tick_rows),
            COPY_TICKS_ALL=0,
            shutdown=mock.Mock(),
            last_error=mock.Mock(return_value=(0, "ok")),
        )
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            ticks, status = gateway.read_trade_ticks(
                "EURUSD",
                opened_at_msc,
                opened_at_msc + 10_000,
                expected_account_login=77,
            )

        self.assertEqual(status, "OK")
        self.assertEqual(len(ticks), 2)
        mt5.copy_ticks_range.assert_called_once()
        mt5.shutdown.assert_called_once()

        mt5.account_info.return_value = SimpleNamespace(login=88)
        with mock.patch.object(gateway, "_module", return_value=mt5):
            ticks, status = gateway.read_trade_ticks(
                "EURUSD",
                opened_at_msc,
                opened_at_msc + 10_000,
                expected_account_login=77,
            )
        self.assertEqual(ticks, ())
        self.assertIn("account changed", status)
        mt5.copy_ticks_range.assert_called_once()
        self.assertEqual(mt5.shutdown.call_count, 2)

    def test_refresh_cycle_rejects_unscoped_legacy_tick_path(self):
        closed_at = int(time.time()) - 1
        opened_at = closed_at - 10
        opened_at_msc = opened_at * 1000 + 100
        closed_at_msc = closed_at * 1000 + 900
        entry = DemoDeal(
            ticket=701,
            timestamp=opened_at_msc,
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
            order_ticket=702,
            account_login=77,
            account_server="Broker-Demo",
        )
        exit_deal = DemoDeal(
            ticket=703,
            timestamp=closed_at_msc,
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
            order_ticket=703,
            account_login=77,
            account_server="Broker-Demo",
        )

        class FakeGateway(MT5DemoGateway):
            def __init__(self):
                self.tick_reads = 0

            def read_snapshot(self, symbols):
                _ = symbols
                pair = PairSnapshot(
                    "EURUSD",
                    "EURUSD",
                    (),
                    1.1,
                    1.1001,
                    0.0001,
                    0.00001,
                    1,
                    0.01,
                    10,
                    0.01,
                    5,
                    0,
                    (),
                )
                return BrokerSnapshot(
                    AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Broker-Demo", free_margin=8_000),
                    (pair,),
                )

            def read_trade_ticks(
                self, symbol, opened_at_msc, closed_at_msc, *, expected_account_login
            ):
                self.tick_reads += 1
                _ = symbol, expected_account_login
                return (
                    (
                        TradeTick(opened_at_msc, 1.1, 1.1001),
                        TradeTick(closed_at_msc, 1.11, 1.1101),
                    ),
                    "OK",
                )

            def read_demo_deals(
                self, *, expected_account_login, expected_server, expected_trade_mode
            ):
                _ = expected_account_login, expected_server, expected_trade_mode
                return (entry, exit_deal), "Synced"

        class EmptyNews:
            def fetch(self):
                return [], "News unavailable in this test."

        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            journal.record_trade_context(
                account_login=77,
                account_server="Broker-Demo",
                order_ticket=702,
                symbol="EURUSD",
                side="BUY",
                context={
                    "stop_distance": 0.001,
                    "tick_size": 0.00001,
                    "tick_value": 1,
                },
            )
            journal.record_deals((entry, exit_deal), account_server="Broker-Demo")
            gateway = FakeGateway()
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=EmptyNews(),
                calendar_agent=AvailableCalendar(),
                journal=journal,
                state_path=Path(temporary) / "risk.json",
            )
            result = coordinator.run_cycle(
                auto_demo_enabled=False,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=5,
            )
            trade = journal.learning_report(
                account_login=77,
                account_server="Broker-Demo",
            ).recent_trades[0]

        self.assertIn("legacy path-review sidecar is not server-scoped", result.journal_status)
        self.assertIn("no history was read or review persisted", result.journal_status)
        self.assertEqual(gateway.tick_reads, 0)
        self.assertEqual(trade.path_status, "UNAVAILABLE")
        self.assertEqual(trade.tick_count, 0)

    def test_portfolio_backtest_loads_every_supported_symbol(self):
        class HistoryGateway(MT5DemoGateway):
            def __init__(self):
                self.requested = []

            def read_backtest_pair(self, requested, count=50_000):
                self.requested.append((requested, count))
                return PairSnapshot(
                    requested_symbol=requested,
                    symbol=requested,
                    candles=(),
                    bid=None,
                    ask=None,
                    spread=None,
                    tick_size=0.00001,
                    tick_value=1,
                    volume_min=0.01,
                    volume_max=10,
                    volume_step=0.01,
                    digits=5,
                    stop_level=0,
                    positions=(),
                    candles_by_timeframe={
                        "H4": (),
                        "H1": (),
                        "M30": (),
                        "M15": (),
                        "M5": (),
                    },
                    point=0.00001,
                )

        gateway = HistoryGateway()
        with tempfile.TemporaryDirectory() as temporary:
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
            )
            with (
                mock.patch(
                    "desk_runtime.run_portfolio_validation",
                    return_value=object(),
                ) as validate,
                mock.patch(
                    "desk_runtime.format_portfolio_validation_report",
                    return_value="portfolio report",
                ),
            ):
                result = coordinator.run_backtest(
                    "PORTFOLIO",
                    reward_risk=2,
                    costs=BacktestCosts(),
                    bars=1_000,
                    starting_equity=12_000,
                    risk_percent=0.5,
                    daily_loss_percent=4,
                    overall_loss_percent=8,
                )

        self.assertEqual(result, "portfolio report")
        self.assertEqual(
            gateway.requested,
            [
                ("EURUSD", 1_000),
                ("GBPUSD", 1_000),
                ("USDJPY", 1_000),
                ("XAUUSD", 1_000),
            ],
        )
        self.assertEqual(len(validate.call_args.args[0]), 4)
        self.assertEqual(validate.call_args.kwargs["starting_equity"], 12_000)
        self.assertEqual(validate.call_args.kwargs["risk_percent"], 0.5)
        self.assertEqual(validate.call_args.kwargs["max_open_positions"], 3)
        self.assertEqual(validate.call_args.kwargs["daily_loss_percent"], 4)
        self.assertEqual(validate.call_args.kwargs["overall_loss_percent"], 8)

    def test_daily_loss_guard_persists_baseline_and_stops_at_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "risk.json"
            guard = DailyLossGuard(path)
            allowed, message = guard.allowed(10_000, 2, account_id=7)
            self.assertTrue(allowed)
            self.assertIn("9800.00", message)
            self.assertEqual(json.loads(path.read_text())["starting_equity"], 10_000)
            allowed, message = guard.allowed(9_800, 2, account_id=7)
            self.assertFalse(allowed)
            self.assertIn("Daily loss limit reached", message)

    def test_daily_equity_stop_latches_until_next_utc_trading_day(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = DailyLossGuard(Path(temporary) / "risk.json")
            with mock.patch.object(
                DailyLossGuard, "_trading_date", return_value="2026-10-30"
            ):
                initial = guard.evaluate(10_000, 5, 10, 7)
                self.assertTrue(initial.allowed)
                stopped = guard.evaluate(9_499, 5, 10, 7)
                self.assertFalse(stopped.allowed)
                self.assertTrue(stopped.daily_stopped)
                recovered_equity = guard.evaluate(9_800, 5, 10, 7)
                self.assertFalse(recovered_equity.allowed)
            with mock.patch.object(
                DailyLossGuard, "_trading_date", return_value="2026-11-02"
            ):
                next_day = guard.evaluate(9_800, 5, 10, 7)
            self.assertTrue(next_day.allowed)
            self.assertEqual(next_day.daily_floor, 9_310)
            self.assertEqual(next_day.overall_floor, 9_000)

    def test_overall_stop_persists_until_manual_baseline_reset(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "risk.json"
            guard = DailyLossGuard(path)
            with mock.patch.object(
                DailyLossGuard, "_trading_date", return_value="2026-10-30"
            ):
                guard.evaluate(10_000, 5, 10, 7)
                stopped = guard.evaluate(8_900, 5, 10, 7)
                self.assertTrue(stopped.overall_stopped)
            restarted_guard = DailyLossGuard(path)
            with mock.patch.object(
                DailyLossGuard, "_trading_date", return_value="2026-11-02"
            ):
                still_stopped = restarted_guard.evaluate(9_500, 5, 10, 7)
            self.assertFalse(still_stopped.allowed)
            self.assertTrue(still_stopped.overall_stopped)
            self.assertFalse(still_stopped.daily_stopped)
            restarted_guard.reset_overall_baseline(9_500, 7)
            with mock.patch.object(
                DailyLossGuard, "_trading_date", return_value="2026-11-02"
            ):
                reset = restarted_guard.evaluate(9_500, 5, 10, 7)
            self.assertTrue(reset.allowed)
            self.assertEqual(reset.overall_floor, 8_550)

    def test_manual_overall_reset_does_not_clear_same_day_daily_stop(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = DailyLossGuard(Path(temporary) / "risk.json")
            with mock.patch.object(
                DailyLossGuard, "_trading_date", return_value="2026-10-30"
            ):
                guard.evaluate(10_000, 5, 10, 7)
                guard.evaluate(9_499, 5, 10, 7)
                guard.reset_overall_baseline(9_499, 7)
                status = guard.evaluate(9_499, 5, 10, 7)
            self.assertFalse(status.allowed)
            self.assertTrue(status.daily_stopped)

    def test_equity_baseline_is_bound_to_the_mt5_account(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = DailyLossGuard(Path(temporary) / "risk.json")
            with mock.patch.object(
                DailyLossGuard, "_trading_date", return_value="2026-10-30"
            ):
                guard.evaluate(10_000, 5, 10, 7)
                switched_account = guard.evaluate(10_000, 5, 10, 8)
            self.assertFalse(switched_account.allowed)
            self.assertTrue(switched_account.account_mismatch)
            self.assertIn("different MT5 account", switched_account.message)

    def test_emergency_close_source_stop_preserves_positions_after_loss_limit(self):
        losing = PositionSnapshot(101, "EURUSD", "BUY", 0.1, 0, 0, -100, DESK_MAGIC)
        winning = PositionSnapshot(102, "EURUSD", "SELL", 0.1, 0, 0, 25, DESK_MAGIC)
        manual = PositionSnapshot(103, "EURUSD", "BUY", 0.1, 0, 0, -500, 999)

        class FakeGateway:
            def __init__(self, equity_after_losses):
                self.equity = 9_400
                self.equity_after_losses = equity_after_losses
                self.positions = [losing, winning, manual]
                self.close_calls = []
                self.read_count = 0
                self.login = 7
                self.server = "Practice-A"
                self.trade_mode = 0

            def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
                _ = symbols
                self.read_count += 1
                if self.read_count == 2:
                    self.equity = self.equity_after_losses
                pair = PairSnapshot(
                    "EURUSD",
                    "EURUSD",
                    (),
                    1.0,
                    1.0001,
                    0.0001,
                    0.0001,
                    10,
                    0.01,
                    10,
                    0.01,
                    5,
                    0,
                    tuple(self.positions),
                )
                return BrokerSnapshot(
                    AccountSnapshot(
                        self.equity, self.equity, self.trade_mode, "USD", self.login,
                        free_margin=8_000, server=self.server,
                    ),
                    (pair,),
                )

            def calculate_demo_volume(
                self,
                pair: PairSnapshot,
                equity: float,
                risk_percent: float,
                stop_distance: float,
            ) -> tuple[float, str]:
                _ = pair, equity, risk_percent, stop_distance
                return 0.01, "risk sized"

            def place_demo_buy(self, *args, **kwargs):
                _ = args, kwargs
                return "unexpected buy"

            def place_demo_sell(self, *args, **kwargs):
                _ = args, kwargs
                return "unexpected sell"

            def close_demo_position(self, ticket: int, symbol: str, **identity) -> str:
                _ = symbol
                if (
                    identity.get("expected_account_login") != self.login
                    or identity.get("expected_server") != self.server
                    or identity.get("required_trade_mode") != self.trade_mode
                ):
                    return "BLOCKED: demo identity changed."
                self.close_calls.append(ticket)
                self.positions = [position for position in self.positions if position.ticket != ticket]
                return f"closed {ticket}"

        class AvailableNews:
            def fetch(self):
                return [
                    NewsItem(
                        int(time.time()),
                        "Wire",
                        "Forex markets update",
                        "",
                        "https://example.test",
                    )
                ], "Finnhub: 1 Forex headline(s) retrieved."

        for equity_after_losses in (9_400, 9_600):
            with self.subTest(equity_after_losses=equity_after_losses):
                with tempfile.TemporaryDirectory() as temporary:
                    gateway = FakeGateway(equity_after_losses)
                    coordinator = DeskAgentCoordinator(
                        gateway=gateway,
                        news_agent=AvailableNews(),
                        calendar_agent=AvailableCalendar(),
                        journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                        state_path=Path(temporary) / "risk.json",
                        news_gate_mode="off",
                    )
                    coordinator.daily_guard.evaluate(10_000, 5, 10, 7)
                    result = coordinator.run_cycle(
                        auto_demo_enabled=True,
                        risk_percent=0.25,
                        reward_risk=2,
                        max_daily_loss_percent=5,
                        max_overall_loss_percent=10,
                    )
                self.assertEqual(gateway.close_calls, [])
                self.assertIn("unconditional source-code safety stop", result.bot_status)
                self.assertEqual(
                    [position.ticket for position in gateway.positions],
                    [101, 102, 103],
                )

    def test_source_stop_blocks_even_approved_or_debated_demo_proposals(self):
        timeframes = aligned_timeframes([100.0] * 45 + [101.0])
        candles = timeframes["H1"]
        PairSnapshot(
            "EURUSD", "EURUSD", candles, 100.9999, 101.0, 0.0001,
            0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0, (),
            candles_by_timeframe=timeframes,
            server_time=1_700_000_000,
        )

        class FakeGateway:
            def __init__(self):
                self.orders = []
                self.call_count = 0

            def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
                self.call_count += 1
                server_time = 1_700_000_000 + (self.call_count - 1) * 300
                num_closes = 45 + (self.call_count - 1)
                closes = [100.0] * num_closes + [101.0]
                timeframes = aligned_timeframes(closes)
                candles = timeframes["H1"]
                pair = PairSnapshot(
                    "EURUSD", "EURUSD", candles, 100.9999, 101.0, 0.0001,
                    0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0, (),
                    candles_by_timeframe=timeframes,
                    server_time=server_time,
                )
                return BrokerSnapshot(
                    AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Broker-Demo", free_margin=8_000),
                    (pair,),
                )

            def calculate_demo_volume(
                self,
                pair: PairSnapshot,
                equity: float,
                risk_percent: float,
                stop_distance: float,
            ) -> tuple[float, str]:
                _ = pair, equity, risk_percent, stop_distance
                return 0.01, "risk sized"

            def place_demo_buy(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("buy")
                return OrderReceipt(
                    "BUY EURUSD filled; ticket 345, volume 0.01, entry 1.1, SL 1.09, TP 1.12.",
                    state="filled", broker_ticket=345,
                    executed_volume=0.01, requested_volume=0.01,
                )

            def place_demo_sell(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("sell")
                return OrderReceipt("demo sell sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def close_demo_position(self, ticket: int, symbol: str, **identity) -> str:
                _ = identity
                return f"closed {ticket} on {symbol}"

        class AvailableNews:
            def fetch(self):
                return [
                    NewsItem(int(time.time()), "Wire", "Forex markets update", "", "https://example.test")
                ], "Finnhub: 1 Forex headline(s) retrieved."

        with tempfile.TemporaryDirectory() as temporary:
            gateway = FakeGateway()
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=AvailableNews(),
                calendar_agent=AvailableCalendar(),
                journal=journal,
                state_path=Path(temporary) / "risk.json",
                news_gate_mode="off",
            )
            with mock.patch.object(journal, "consecutive_losses", return_value=5):
                loss_paused = coordinator.run_cycle(
                    auto_demo_enabled=True,
                    risk_percent=0.25,
                    reward_risk=2,
                    max_daily_loss_percent=2,
                )
            self.assertIn("5 consecutive losses; threshold 5", loss_paused.reports[0].action)
            self.assertIn("kill switch is active", loss_paused.reports[0].action.lower())
            gateway.read_demo_deals = mock.Mock(return_value=((), "Synced fixture history"))
            coordinator.reset_portfolio_kill_switch(
                expected_account_login=77,
                expected_account_server="Broker-Demo",
                expected_trade_mode=0,
            )

            normal = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
            self.assertNotIn("kill switch", normal.reports[0].action.lower())

            with mock.patch(
                "desk_runtime.debate_signal",
                return_value=SimpleNamespace(
                    approved=False,
                    rationale="test consensus rejection",
                ),
            ) as debate:
                rejected = coordinator.run_cycle(
                    auto_demo_enabled=True,
                    risk_percent=0.25,
                    reward_risk=2,
                    max_daily_loss_percent=2,
                )
            self.assertIn("new entries are disabled", rejected.reports[0].action)
            debate.assert_called_once()
            self.assertEqual(
                debate.call_args.kwargs["strategy_id"],
                BASELINE_STRATEGY,
            )
            coordinator.local_llm_reviewer.enabled = True
            with mock.patch.object(
                coordinator.local_llm_reviewer,
                "review",
                return_value=LocalLLMAdvisory(
                    True,
                    True,
                    "Model sees a continuation pattern.",
                    ("There are two conflicting timeframes.",),
                    "Local LLM advisory only; it has no approval or execution authority.",
                ),
            ):
                result = coordinator.run_cycle(
                    auto_demo_enabled=True,
                    risk_percent=0.25,
                    reward_risk=2,
                    max_daily_loss_percent=2,
                )
            self.assertIn("new entries are disabled", result.reports[0].action)
            self.assertEqual(gateway.orders, [])
            self.assertTrue(result.reports[0].agent_verdict.approved)
            self.assertIn(
                "no approval or execution authority",
                result.reports[0].llm_advisory.status,
            )

            gateway.orders.clear()
            with mock.patch.object(
                coordinator.local_llm_reviewer,
                "review",
                return_value=LocalLLMAdvisory(
                    True,
                    True,
                    "Model sees a continuation pattern.",
                    ("There are two conflicting timeframes.",),
                    "Local LLM advisory only; it has no approval or execution authority.",
                ),
            ) as llm_review:
                shadow_only = coordinator.run_cycle(
                    auto_demo_enabled=False,
                    risk_percent=0.25,
                    reward_risk=2,
                    max_daily_loss_percent=2,
                )
            self.assertEqual(len(gateway.orders), 0)
            llm_review.assert_called_once()
            self.assertEqual(
                shadow_only.reports[0].llm_advisory.summary,
                "Model sees a continuation pattern.",
            )
            self.assertEqual(
                shadow_only.reports[0].llm_advisory.cautions,
                ("There are two conflicting timeframes.",),
            )
            self.assertEqual(
                shadow_only.reports[0].agent_verdict.opinions[-1].role,
                "Coordinator",
            )
            with mock.patch.object(
                journal,
                "review_trade_memory",
                return_value=TradeMemoryReview(
                    similar_positions=5,
                    scored_positions=5,
                    losses=5,
                    net_r=-5.0,
                    average_net_r=-1.0,
                    blocks_entry=True,
                    message="Memory critic veto: repeated same-regime losses.",
                ),
            ):
                memory_blocked = coordinator.run_cycle(
                    auto_demo_enabled=True,
                    risk_percent=0.25,
                    reward_risk=2,
                    max_daily_loss_percent=2,
                )
            self.assertEqual(gateway.orders, [])
            self.assertIn("new entries are disabled", memory_blocked.reports[0].action)
            self.assertTrue(memory_blocked.reports[0].agent_verdict.approved)
            self.assertTrue(memory_blocked.reports[0].agent_verdict.opinions[2].approved)
            gateway.orders.clear()
            now = int(time.time()) * 1000
            journal.record_deals(
                (
                    DemoDeal(
                        800, now, "EURUSD", "BUY", "IN", 0.01, 1.1,
                        0, 0, 0, 0, "EXPERT", 900, 345, 77,
                    ),
                    DemoDeal(
                        801, now + 60_000, "EURUSD", "SELL", "OUT", 0.01, 1.12,
                        20, 0, 0, 0, "TP", 900, 346, 77,
                    ),
                ),
                account_server="Broker-Demo",
            )
            learned = journal.learning_report(
                account_login=77,
                account_server="Broker-Demo",
            )
            self.assertEqual(learned.completed_trades, 1)
            self.assertEqual(learned.recent_trades[0].decision_context, "")
            self.assertEqual(
                journal.reflect_completed_trades(
                    account_login=77, account_server="Broker-Demo"
                ),
                1,
            )
            reflection = journal.recent_trade_reflections(
                account_login=77, account_server="Broker-Demo"
            )[0]
            self.assertEqual(reflection.side, "BUY")

    def test_coordinator_routes_aligned_short_signal_to_demo_sell(self):
        timeframes = aligned_timeframes([100.0] * 45 + [99.0])
        candles = timeframes["H1"]
        pair = PairSnapshot(
            "EURUSD", "EURUSD", candles, 100.9999, 101.0, 0.0001,
            0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0, (),
            candles_by_timeframe=timeframes,
            server_time=1_700_000_000,
        )

        class FakeGateway:
            orders = []

            def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
                _ = symbols
                return BrokerSnapshot(
                    AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Broker-Demo", free_margin=8_000),
                    (pair,),
                )

            def calculate_demo_volume(
                self,
                pair: PairSnapshot,
                equity: float,
                risk_percent: float,
                stop_distance: float,
            ) -> tuple[float, str]:
                _ = pair, equity, risk_percent, stop_distance
                return 0.01, "risk sized"

            def place_demo_buy(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("buy")
                return OrderReceipt("demo buy sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def place_demo_sell(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("sell")
                return OrderReceipt("demo sell sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def close_demo_position(self, ticket: int, symbol: str, **identity) -> str:
                _ = identity
                return f"closed {ticket} on {symbol}"

        class AvailableNews:
            def fetch(self):
                return [
                    NewsItem(
                        int(time.time()),
                        "Wire",
                        "Forex markets update",
                        "",
                        "https://example.test",
                    )
                ], "Finnhub: 1 Forex headline(s) retrieved."

        with tempfile.TemporaryDirectory() as temporary:
            gateway = FakeGateway()
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=AvailableNews(),
                calendar_agent=AvailableCalendar(),
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
                news_gate_mode="off",
            )
            result = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
        self.assertEqual(result.reports[0].analysis.signal, "SELL")
        self.assertEqual(gateway.orders, [])
        self.assertIn("new entries are disabled", result.reports[0].action)

    def test_one_bar_guard_blocks_reentry_on_same_bar(self):
        """The source stop blocks entries regardless of one-bar signals."""
        timeframes = aligned_timeframes([100.0] * 45 + [101.0])
        candles = timeframes["H1"]
        pair = PairSnapshot(
            "EURUSD", "EURUSD", candles, 100.9999, 101.0, 0.0001,
            0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0, (),
            candles_by_timeframe=timeframes,
            server_time=1_700_000_000,
        )

        class SameBarFakeGateway:
            def __init__(self):
                self.orders = []

            def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
                _ = symbols
                return BrokerSnapshot(
                    AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Broker-Demo", free_margin=8_000),
                    (pair,),
                )

            def calculate_demo_volume(
                self,
                pair: PairSnapshot,
                equity: float,
                risk_percent: float,
                stop_distance: float,
            ) -> tuple[float, str]:
                _ = pair, equity, risk_percent, stop_distance
                return 0.01, "risk sized"

            def place_demo_buy(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("buy")
                return OrderReceipt("demo buy sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def place_demo_sell(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("sell")
                return OrderReceipt("demo sell sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def close_demo_position(self, ticket: int, symbol: str, **identity) -> str:
                _ = identity
                return f"closed {ticket} on {symbol}"

        with tempfile.TemporaryDirectory() as temporary:
            gateway = SameBarFakeGateway()
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=AvailableNews(),
                calendar_agent=AvailableCalendar(),
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
                news_gate_mode="off",
            )
            # The proposal may be computed, but the source stop blocks execution.
            result1 = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
            self.assertEqual(result1.reports[0].analysis.signal, "BUY")
            self.assertEqual(len(gateway.orders), 0)
            self.assertIn("unconditional source-code safety stop", result1.bot_status)

            # Same bar remains blocked; no simulated fill can consume it.
            result2 = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
            self.assertEqual(result2.reports[0].analysis.signal, "BUY")
            self.assertEqual(len(gateway.orders), 0)

    def test_one_bar_guard_allows_reentry_after_block_on_same_bar(self):
        """Challenge recovery cannot bypass the unconditional source stop."""
        from desk_agents import Challenge

        timeframes = aligned_timeframes([100.0] * 45 + [101.0])
        candles = timeframes["H1"]
        pair = PairSnapshot(
            "EURUSD", "EURUSD", candles, 100.9999, 101.0, 0.0001,
            0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0, (),
            candles_by_timeframe=timeframes,
            server_time=1_700_000_000,
        )

        class SameBarFakeGateway:
            def __init__(self):
                self.orders = []

            def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
                _ = symbols
                return BrokerSnapshot(
                    AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Broker-Demo", free_margin=8_000),
                    (pair,),
                )

            def calculate_demo_volume(
                self,
                pair: PairSnapshot,
                equity: float,
                risk_percent: float,
                stop_distance: float,
            ) -> tuple[float, str]:
                _ = pair, equity, risk_percent, stop_distance
                return 0.01, "risk sized"

            def place_demo_buy(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("buy")
                return OrderReceipt("demo buy sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def place_demo_sell(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("sell")
                return OrderReceipt("demo sell sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def close_demo_position(self, ticket: int, symbol: str, **identity) -> str:
                _ = identity
                return f"closed {ticket} on {symbol}"

        with tempfile.TemporaryDirectory() as temporary:
            gateway = SameBarFakeGateway()
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=AvailableNews(),
                calendar_agent=AvailableCalendar(),
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
                news_gate_mode="off",
            )
            # Mock challenge: blocked on cycle 1, approved on cycle 2
            call_count = [0]

            def mock_review(*args, **kwargs):
                call_count[0] += 1
                if call_count[0] == 1:
                    return Challenge(
                        False,
                        "BLOCKED BY CHALLENGER",
                        ("News feed is unavailable; entries blocked.",),
                        (),
                    )
                return Challenge(True, "APPROVED", (), ())

            coordinator.challenge_agent.review = mock_review

            # First cycle: blocked → no order → bar NOT marked
            coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
            self.assertEqual(len(gateway.orders), 0)

            # Approval still cannot enable order execution.
            result2 = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
            self.assertEqual(len(gateway.orders), 0)
            self.assertEqual(result2.reports[0].analysis.signal, "BUY")
            self.assertIn("unconditional source-code safety stop", result2.bot_status)

            # Third cycle: same bar → guard blocks re-entry → WAIT, no new order
            result3 = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
            self.assertEqual(result3.reports[0].analysis.signal, "BUY")
            self.assertEqual(len(gateway.orders), 0)


    def test_coordinator_blocks_entries_at_three_desk_positions(self):
        timeframes = aligned_timeframes([100.0] * 45 + [101.0])
        symbols = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")
        tuple(
            PairSnapshot(
                symbol,
                symbol,
                timeframes["H1"] if symbol == "EURUSD" else (),
                100.0,
                100.0001,
                0.0001,
                0.0001,
                10.0,
                0.01,
                10.0,
                0.01,
                5,
                0.0,
                (
                    PositionSnapshot(
                        index,
                        symbol,
                        "BUY",
                        0.01,
                        0,
                        0,
                        0,
                        DESK_MAGIC,
                    ),
                ) if symbol != "EURUSD" else (),
                candles_by_timeframe=timeframes if symbol == "EURUSD" else {},
                server_time=1_700_000_000,
            )
            for index, symbol in enumerate(symbols, start=1)
        )

        class FakeGateway:
            def __init__(self):
                self.orders = []

            def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
                _ = symbols
                timeframes = aligned_timeframes([100.0] * 45 + [101.0])
                candles = timeframes["H1"]
                pairs = []
                for index, symbol in enumerate(("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"), start=1):
                    has_positions = symbol != "EURUSD"
                    pair_positions = (
                        (PositionSnapshot(index, symbol, "BUY", 0.01, 0, 0, 0, DESK_MAGIC),)
                        if has_positions
                        else ()
                    )
                    pair_candles = timeframes if symbol == "EURUSD" else {}
                    pair = PairSnapshot(
                        symbol, symbol, candles, 100.0, 100.0001, 0.0001,
                        0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0,
                        pair_positions,
                        candles_by_timeframe=pair_candles,
                        server_time=1_700_000_000,
                    )
                    pairs.append(pair)
                return BrokerSnapshot(
                    AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Broker-Demo", free_margin=8_000),
                    tuple(pairs),
                )

            def calculate_demo_volume(
                self,
                pair: PairSnapshot,
                equity: float,
                risk_percent: float,
                stop_distance: float,
            ) -> tuple[float, str]:
                _ = pair, equity, risk_percent, stop_distance
                return 0.01, "risk sized"

            def place_demo_buy(self, *args, **kwargs):
                _ = args, kwargs
                self.orders.append("buy")
                return OrderReceipt("demo buy sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def place_demo_sell(self, *args, **kwargs):
                _ = args, kwargs
                self.orders.append("sell")
                return OrderReceipt("demo sell sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def close_demo_position(self, ticket, symbol, **identity):
                return f"closed {ticket} on {symbol}"

        class AvailableNews:
            def fetch(self):
                return [
                    NewsItem(
                        int(time.time()),
                        "Wire",
                        "Forex markets update",
                        "",
                        "https://example.test",
                    )
                ], "Finnhub: 1 Forex headline(s) retrieved."

        with tempfile.TemporaryDirectory() as temporary:
            gateway = FakeGateway()
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=AvailableNews(),
                calendar_agent=AvailableCalendar(),
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
                news_gate_mode="off",
            )
            result = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=5,
            )
        self.assertEqual(gateway.orders, [])
        self.assertIn("unconditional source-code safety stop", result.bot_status)

    def test_coordinator_never_opens_when_news_feed_fails(self):
        timeframes = aligned_timeframes([100.0] * 45 + [101.0])
        pair = PairSnapshot(
            "EURUSD", "EURUSD", timeframes["H1"], 100.9999, 101.0, 0.0001,
            0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0, (),
            candles_by_timeframe=timeframes,
            server_time=1_700_000_000,
        )

        class FakeGateway:
            orders = []

            def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
                _ = symbols
                return BrokerSnapshot(
                    AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Broker-Demo", free_margin=8_000),
                    (pair,),
                )

            def calculate_demo_volume(
                self,
                pair: PairSnapshot,
                equity: float,
                risk_percent: float,
                stop_distance: float,
            ) -> tuple[float, str]:
                _ = pair, equity, risk_percent, stop_distance
                return 0.01, "risk sized"

            def place_demo_buy(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("buy")
                return OrderReceipt("demo buy sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def place_demo_sell(
                self,
                pair: PairSnapshot,
                analysis: PairAnalysis,
                *,
                risk_percent: float,
                reward_risk: float,
                **identity: object,
            ) -> str:
                _ = pair, analysis, risk_percent, reward_risk
                self.orders.append("sell")
                return OrderReceipt("demo sell sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

            def close_demo_position(self, ticket: int, symbol: str, **identity) -> str:
                _ = identity
                return f"closed {ticket} on {symbol}"

        class FailedNews:
            def fetch(self):
                return [], "Finnhub news unavailable."

        with tempfile.TemporaryDirectory() as temporary:
            gateway = FakeGateway()
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=AvailableNews(),
                calendar_agent=AvailableCalendar(),
                journal=DemoTradeJournal(Path(temporary) / "journal.sqlite3"),
                state_path=Path(temporary) / "risk.json",
            )
            result = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
        self.assertEqual(gateway.orders, [])
        self.assertFalse(result.reports[0].challenge.approved)

    def test_session_classification_uses_utc(self):
        self.assertEqual(session_for_timestamp(0), "Asia")
        self.assertEqual(session_for_timestamp(8 * 3600), "London")
        self.assertEqual(session_for_timestamp(14 * 3600), "New York")

    def test_news_agent_matches_currency_names_and_codes(self):
        self.assertTrue(news_mentions_currency("Eurozone inflation rises", "EUR"))
        self.assertTrue(news_mentions_currency("Bank of Japan policy", "JPY"))
        self.assertTrue(news_mentions_currency("Gold prices advance", "XAU"))
        self.assertFalse(news_mentions_currency("FedEx expands routes", "USD"))

    def test_signal_log_deduplicates_repeated_signal_reason(self):
        """Same (signal, reason) across cycles logs once; a change logs again."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "journal.sqlite3"
            gateway = FakeGatewayForSignalLog()
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=AvailableNews(),
                calendar_agent=AvailableCalendar(),
                journal=DemoTradeJournal(path),
                state_path=Path(temporary) / "risk.json",
                news_gate_mode="off",
            )
            # First cycle: UP trend → BUY
            gateway.candles = aligned_timeframes([100.0] * 44 + [101.0] * 1)
            coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
            # Second cycle: same data → same signal/reason → no new row
            gateway.candles = aligned_timeframes([100.0] * 44 + [101.0] * 1)
            coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )
            # Third cycle: flat → WAIT → new row
            gateway.candles = aligned_timeframes([100.0] * 45)
            coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.25,
                reward_risk=2,
                max_daily_loss_percent=2,
            )

            with coordinator.journal._connect() as connection:
                rows = connection.execute(
                    "SELECT symbol, signal FROM journal_events WHERE kind = 'signal_log' ORDER BY timestamp"
                ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0], ("EURUSD", "BUY"))
            self.assertEqual(rows[1], ("EURUSD", "WAIT"))


class FakeGatewayForSignalLog:
    def __init__(self):
        self.candles = aligned_timeframes([100.0] * 44 + [101.0] * 1)

    def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
        _ = symbols
        pair = PairSnapshot(
            "EURUSD",
            "EURUSD",
            self.candles["H1"],
            100.9999,
            101.0,
            0.0001,
            0.0001,
            10.0,
            0.01,
            10.0,
            0.01,
            5,
            0.0,
            (),
            candles_by_timeframe=self.candles,
            server_time=1_700_000_000,
        )
        return BrokerSnapshot(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Broker-Demo", free_margin=8_000),
            (pair,),
        )

    def calculate_demo_volume(
        self,
        pair: PairSnapshot,
        equity: float,
        risk_percent: float,
        stop_distance: float,
    ) -> tuple[float, str]:
        _ = pair, equity, risk_percent, stop_distance
        return 0.01, "risk sized"

    def place_demo_buy(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
        **identity: object,
    ) -> str:
        _ = pair, analysis, risk_percent, reward_risk
        return OrderReceipt("demo buy sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

    def place_demo_sell(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
        **identity: object,
    ) -> str:
        _ = pair, analysis, risk_percent, reward_risk
        return OrderReceipt("demo sell sent", state="filled", broker_ticket=987, executed_volume=0.01, requested_volume=0.01)

    def close_demo_position(self, ticket: int, symbol: str) -> str:
        return f"closed {ticket} on {symbol}"


if __name__ == "__main__":
    unittest.main()
