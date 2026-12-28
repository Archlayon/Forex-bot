from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import desk_runtime
from desk_agents import Challenge, PairAnalysis, SimulationResult
from desk_journal import DemoTradeJournal
from desk_kill_switch import PortfolioKillSwitch
from desk_risk import RiskGuard
from mt5_demo import AccountSnapshot, BrokerSnapshot, Candle, PairSnapshot


class OfflineGateway:
    """Deterministic fixture: no MT5 module, socket, or broker access."""

    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.order_calls = []

    def read_snapshot(self, symbols):
        assert tuple(symbols) == desk_runtime.SYMBOLS
        return self.snapshot

    def calculate_demo_volume(self, pair, equity, risk_percent, stop_distance):
        return 0.10, "fixture volume"

    def place_demo_buy(self, *args, **kwargs):
        self.order_calls.append(("BUY", args, kwargs))
        return "UNEXPECTED ORDER CALL"

    def place_demo_sell(self, *args, **kwargs):
        self.order_calls.append(("SELL", args, kwargs))
        return "UNEXPECTED ORDER CALL"


class FixedSignalAgent:
    def __init__(self, analysis, playbook):
        self.analysis = analysis
        self.playbook = playbook

    def analyze(self, *args, **kwargs):
        return self.analysis

    def playbook_for(self, symbol):
        return self.playbook


class OfflineRuntimeBoundaryIntegrationTests(unittest.TestCase):
    def test_journal_threshold_persistence_oserror_prevents_attempt_and_placement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kill_path = root / "portfolio_kill_switch.json"
            journal = DemoTradeJournal(root / "journal.sqlite3")
            kill_switch = PortfolioKillSwitch(kill_path)
            daily_guard = desk_runtime.DailyLossGuard(root / "daily-risk.json")

            stamp = int(time.time()) // 300 * 300 - 300
            candle = Candle(stamp, 1.1000, 1.1010, 1.0990, 1.1005)
            account = AccountSnapshot(
                balance=10_000.0,
                equity=10_000.0,
                trade_mode=0,
                currency="USD",
                login=77,
                free_margin=10_000.0,
                server="offline-demo-fixture",
            )
            pairs = tuple(
                PairSnapshot(
                    requested_symbol=symbol,
                    symbol=symbol,
                    candles=(candle,),
                    bid=1.1000,
                    ask=1.1001,
                    spread=0.0001,
                    tick_size=0.00001,
                    tick_value=1.0,
                    volume_min=0.01,
                    volume_max=100.0,
                    volume_step=0.01,
                    digits=5,
                    stop_level=0.0,
                    positions=(),
                    candles_by_timeframe={"M5": (candle,)},
                    point=0.00001,
                    server_time=stamp + 300,
                )
                for symbol in desk_runtime.SYMBOLS
            )
            gateway = OfflineGateway(BrokerSnapshot(account, pairs))

            buy = PairAnalysis(
                symbol="EURUSD",
                signal="BUY",
                close=1.1000,
                fast_sma=1.1010,
                slow_sma=1.0990,
                rsi=55.0,
                atr=0.0010,
                stop_distance=0.0010,
                session="London",
                reason="deterministic integration-test entry candidate",
                confluence_score=1.0,
            )
            wait = PairAnalysis(
                symbol="GBPUSD",
                signal="WAIT",
                close=1.1000,
                fast_sma=1.1000,
                slow_sma=1.1000,
                rsi=50.0,
                atr=0.0010,
                stop_distance=None,
                session="London",
                reason="fixture no-entry",
            )

            coordinator = desk_runtime.DeskAgentCoordinator(
                gateway=gateway,
                news_agent=SimpleNamespace(
                    fetch=lambda: ([], "offline fixture; no news feed")
                ),
                calendar_agent=SimpleNamespace(
                    fetch=lambda: ([], "FinanceCalendar: offline fixture")
                ),
                journal=journal,
                state_path=root / "daily-risk.json",
                kill_switch_path=kill_path,
            )
            coordinator.pair_agents = {
                symbol: FixedSignalAgent(
                    buy if symbol == "EURUSD" else wait,
                    coordinator.strategy_playbooks[symbol],
                )
                for symbol in desk_runtime.SYMBOLS
            }
            coordinator.challenge_agent = SimpleNamespace(
                review=lambda *args, **kwargs: Challenge(True, "APPROVED", ())
            )
            coordinator.scenario_agent = SimpleNamespace(
                simulate=lambda *args, **kwargs: SimulationResult(0, 0, 0, 0.0, "fixture")
            )
            coordinator.daily_guard = daily_guard
            coordinator.portfolio_kill_switch = kill_switch
            coordinator._risk_guard = RiskGuard()
            order_state = coordinator.order_state
            self.addCleanup(order_state.close)
            coordinator._orders_attempted_bars = set()
            coordinator._signal_log = {}
            coordinator._place_order = mock.Mock(wraps=coordinator._place_order)

            original_write_text = Path.write_text
            blocked_temp = kill_path.with_suffix(".tmp")

            def fail_only_kill_switch_temp(path, *args, **kwargs):
                if path == blocked_temp:
                    raise OSError("simulated kill-switch persistence failure")
                return original_write_text(path, *args, **kwargs)

            with mock.patch.object(journal, "consecutive_losses", return_value=5) as losses:
                with mock.patch.object(Path, "write_text", new=fail_only_kill_switch_temp):
                    with mock.patch.object(
                        desk_runtime,
                        "debate_signal",
                        return_value=SimpleNamespace(approved=True, rationale="fixture accepted"),
                    ):
                        with self.assertRaisesRegex(
                            OSError, "simulated kill-switch persistence failure"
                        ):
                            coordinator.run_cycle(
                                auto_demo_enabled=True,
                                expected_account_login=None,
                                risk_percent=0.25,
                                reward_risk=2.0,
                                max_daily_loss_percent=2.0,
                            )

            losses.assert_called_once_with(77, limit=5, after_cursor=None)
            self.assertTrue(kill_switch.status.loss_stopped)
            self.assertEqual(kill_switch.status.consecutive_losses, 5)
            self.assertFalse(kill_path.exists())  # failed write leaves no durable latch file
            coordinator._place_order.assert_not_called()
            self.assertEqual(gateway.order_calls, [])
            self.assertEqual(order_state._order_states, {})
            connection = sqlite3.connect(order_state._db_path)
            try:
                attempt_count = connection.execute(
                    "SELECT COUNT(*) FROM order_state"
                ).fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(attempt_count, 0)


if __name__ == "__main__":
    unittest.main()
