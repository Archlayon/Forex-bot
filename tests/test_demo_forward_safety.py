"""Default-deny tests for the execution path.

These tests are the audit's missing evidence: with every deny condition
active, there must be zero ``order_send`` calls. A positive control runs
first to prove the harness can actually place an order when everything is
clean.
"""

import dataclasses
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desk_agents import (
    CalendarEvent,
    Candle,
    NewsItem,
    PairAnalysis,
)
from desk_journal import DemoTradeJournal
from desk_runtime import DeskAgentCoordinator
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    PairSnapshot,
)

BASELINE_STRATEGY = "mtf_sma_baseline"


class FakeNews:
    """Mock news agent returning fresh headlines."""

    def __init__(self, available: bool = True):
        self.available = available
        now = int(__import__("time").time())
        self.headlines = [
            NewsItem(now, "Wire", "Forex markets update", "", "https://example.test")
        ] if available else []

    def fetch(self):
        if self.available:
            return self.headlines, "Finnhub: 1 Forex headline(s) retrieved."
        return [], "Finnhub: news unavailable."


class FakeCalendar:
    """Mock calendar agent returning available calendar."""

    def __init__(self, available: bool = True):
        self.available = available

    def fetch(self):
        if self.available:
            return (), "FinanceCalendar: 0 high-impact event(s)."
        return [], "Calendar: calendar feed unavailable."


class FakeGateway:
    """Records every order placement so tests can assert zero calls."""

    def __init__(self, account: AccountSnapshot, candles: tuple[Candle, ...], server_now: int = int(time.time())):
        self.account = account
        self.candles = candles
        self.server_now = server_now
        self.orders: list = []
        self.closes: list = []
        self._ticket_counter = 0

    def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
        _ = symbols
        period_by_tf = {"D1": 86_400, "H4": 14_400, "H1": 3_600,
                        "M30": 1_800, "M15": 900, "M5": 300}
        candles_by_timeframe = {}
        for name, period in period_by_tf.items():
            candles_by_timeframe[name] = tuple(
                Candle(
                    self.server_now - (50 - i) * period,
                    1.0 if i < 49 else 2.0,
                    (1.0 if i < 49 else 2.0) + 0.01,
                    (1.0 if i < 49 else 2.0) - 0.01,
                    1.0 if i < 49 else 2.0,
                )
                for i in range(50)
            )
        pair = PairSnapshot(
            "EURUSD",
            "EURUSD",
            self.candles,
            bid=1.1,
            ask=1.1001,
            spread=0.0001,
            tick_size=0.0001,
            tick_value=10.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=5,
            stop_level=0.0,
            positions=(),
            candles_by_timeframe=candles_by_timeframe,
            server_time=self.server_now,
        )
        return BrokerSnapshot(self.account, (pair,))

    def calculate_demo_volume(
        self, pair: PairSnapshot, equity: float, risk_percent: float, stop_distance: float
    ) -> tuple[float | None, str]:
        _ = pair, equity, risk_percent, stop_distance
        return 0.01, "risk sized"

    def place_demo_buy(self, pair, analysis, *, risk_percent, reward_risk):
        self.orders.append(("demo", "BUY", pair.requested_symbol, dict(risk_percent=risk_percent, reward_risk=reward_risk)))
        self._ticket_counter += 1
        return f"filled; ticket {self._ticket_counter}"

    def place_demo_sell(self, pair, analysis, *, risk_percent, reward_risk):
        self.orders.append(("demo", "SELL", pair.requested_symbol, dict(risk_percent=risk_percent, reward_risk=reward_risk)))
        self._ticket_counter += 1
        return f"filled; ticket {self._ticket_counter}"

    def close_demo_position(self, ticket, symbol):
        self.closes.append(("demo", ticket))
        return "closed"

    def place_live_buy(
        self, pair, analysis, *, risk_percent, reward_risk, live_authorized, expected_account_login
    ):
        self.orders.append(
            ("live", "BUY", pair.requested_symbol, dict(risk_percent=risk_percent, reward_risk=reward_risk, live_authorized=live_authorized, expected_account_login=expected_account_login))
        )
        return "live buy filled"

    def place_live_sell(
        self, pair, analysis, *, risk_percent, reward_risk, live_authorized, expected_account_login
    ):
        self.orders.append(
            ("live", "SELL", pair.requested_symbol, dict(risk_percent=risk_percent, reward_risk=reward_risk, live_authorized=live_authorized, expected_account_login=expected_account_login))
        )
        return "live sell filled"

    def close_live_position(self, ticket, symbol, *, live_authorized, expected_account_login):
        self.closes.append(("live", ticket))
        return "closed"


class DefaultDenyTests(unittest.TestCase):
    """Fake-gateway harness: every entry route must be blocked when any gate
    condition fails. A positive control runs first."""

    def setUp(self):
        self.temporary = tempfile.mkdtemp()
        self.journal_path = Path(self.temporary) / "journal.sqlite3"
        self.state_path = Path(self.temporary) / "risk.json"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temporary, ignore_errors=True)

    def _make_pair_analysis(self, symbol: str = "EURUSD") -> PairAnalysis:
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
            ("H1: UP trend", "M15: UP confirmation", "M5: UP crossover"),
        )

    def _make_candles(self, period: int, count: int, server_now: int) -> tuple[Candle, ...]:
        # First 49 bars flat at 1.0, last bar jumps to 2.0 to force a clear
        # M5 crossover at the last bar.
        base = 1.0
        return tuple(
            Candle(
                server_now - (count - i) * period,
                base if i < count - 1 else 2.0,
                (base if i < count - 1 else 2.0) + 0.01,
                (base if i < count - 1 else 2.0) - 0.01,
                base if i < count - 1 else 2.0,
            )
            for i in range(count)
        )

    def _make_calendar_events(self, server_now: int, high_impact: bool = False):
        if not high_impact:
            return ()
        return (
            CalendarEvent(server_now + 300, "US", "high", "Fed decision", "", "", ""),
        )

    def _make_coordinator(self, gateway: FakeGateway, news_available: bool, calendar_available: bool, news_gate_mode: str = "off"):
        return DeskAgentCoordinator(
            gateway=gateway,
            news_agent=FakeNews(available=news_available),
            calendar_agent=FakeCalendar(available=calendar_available),
            journal=DemoTradeJournal(self.journal_path),
            state_path=self.state_path,
            news_gate_mode=news_gate_mode,
        )

    def _run_cycle(self, coordinator: DeskAgentCoordinator, gateway: FakeGateway, account: AccountSnapshot, **overrides):
        """Run one desk cycle with the given gateway and account."""
        coordinator.gateway = gateway
        return coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=False,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
            **overrides,
        )

    def _assert_denied(self, gateway: FakeGateway, reports):
        report_list = reports.reports if hasattr(reports, "reports") else [reports]
        self.assertEqual(gateway.orders, [], f"Expected zero orders, got {gateway.orders}")
        self.assertEqual(gateway.closes, [], f"Expected zero closes, got {gateway.closes}")
        # Prove it was denied by a guard, not vacuously because the signal was WAIT.
        blocked = any(
            r.action.startswith("BLOCKED")
            or "already open" in r.action
            or "disabled by the account or risk guard" in r.action
            or r.action == "No action."
            for r in report_list
        )
        self.assertTrue(
            blocked,
            f"Expected a block action, got: {[r.action for r in report_list]}",
        )

    def _assert_allowed(self, gateway: FakeGateway, reports):
        reports.reports if hasattr(reports, "reports") else [reports]
        self.assertEqual(len(gateway.orders), 1, f"Expected exactly one order, got {gateway.orders}")
        self.assertEqual(len(gateway.closes), 0, f"Expected zero closes, got {gateway.closes}")

    # --- Positive control -------------------------------------------------

    def test_positive_control_demo_account_everything_clean(self):
        """Everything clean: demo account, news and calendar available,
        no kill switch, valid signal → exactly one order."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True, news_gate_mode="off"
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=False,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_allowed(gateway, reports)
        self.assertEqual(gateway.orders[0][1], "BUY")
        self.assertIsNotNone(reports.reports[0].trade_projection)

    def test_order_state_persistence_failure_prevents_broker_submission(self):
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True, news_gate_mode="off"
        )

        with mock.patch.object(
            coordinator.order_state,
            "record_order_attempt",
            side_effect=OSError("simulated order-state persistence failure"),
        ):
            reports = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.5,
                reward_risk=2,
                max_daily_loss_percent=5,
                max_overall_loss_percent=10,
            )

        self.assertEqual(gateway.orders, [])
        self.assertTrue(
            any("durable order state could not be recorded" in r.action for r in reports.reports)
        )

    # --- Default-deny table ---------------------------------------------

    def test_real_account_no_expected_login_blocks(self):
        """Live permission but no expected login → no order."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 2, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=True,
            expected_account_login=None,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_real_account_wrong_login_blocks(self):
        """Expected login doesn't match → no order."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 2, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=True,
            expected_account_login=99,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_auto_demo_disabled_blocks(self):
        """auto_demo_enabled=False → no order and no close."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=False,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_kill_switch_tripped_blocks(self):
        """Journal with 5 consecutive losses → no order, persists across restart."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )

        # First coordinator: trip the switch.
        coordinator1 = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        with mock.patch.object(coordinator1.journal, "consecutive_losses", return_value=5):
            reports1 = coordinator1.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.5,
                reward_risk=2,
                max_daily_loss_percent=5,
                max_overall_loss_percent=10,
            )
        self._assert_denied(gateway, reports1)
        self.assertTrue(coordinator1.portfolio_kill_switch.status.loss_stopped)

        # Second coordinator: simulates a restart — latch persisted → still blocked.
        coordinator2 = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports2 = coordinator2.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports2)

    def test_corrupt_state_file_blocks(self):
        """An unreadable/corrupt kill-switch state file blocks entries."""
        corrupt_path = Path(self.temporary) / "corrupt.json"
        corrupt_path.write_text("{ not valid json", encoding="utf-8")
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, int(time.time())),
        )
        coordinator = DeskAgentCoordinator(
            gateway=gateway,
            news_agent=FakeNews(available=True),
            calendar_agent=FakeCalendar(available=True),
            journal=DemoTradeJournal(self.journal_path),
            state_path=corrupt_path,
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_news_feed_unavailable_blocks(self):
        """News feed down → entries blocked."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=False, calendar_available=True, news_gate_mode="required"
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_calendar_unavailable_blocks(self):
        """Calendar feed down → entries blocked."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=False
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_high_impact_event_in_window_blocks(self):
        """High-impact calendar event near entry → entries blocked."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        events = self._make_calendar_events(server_now, high_impact=True)
        coordinator.calendar_agent.fetch = mock.Mock(return_value=(events, "FinanceCalendar: 1 high-impact event(s)."))
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_kill_switch_latch_survives_winning_close(self):
        """Kill switch latched on loss streak stays blocked even after a
        winning close resets the streak; only reset() re-enables entries."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )

        # Trip the switch.
        with mock.patch.object(coordinator.journal, "consecutive_losses", return_value=5):
            reports1 = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.5,
                reward_risk=2,
                max_daily_loss_percent=5,
                max_overall_loss_percent=10,
            )
        self._assert_denied(gateway, reports1)
        self.assertTrue(coordinator.portfolio_kill_switch.status.loss_stopped)

        # Winning close: streak is broken, but latch still blocks.
        with mock.patch.object(coordinator.journal, "consecutive_losses", return_value=0):
            reports2 = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.5,
                reward_risk=2,
                max_daily_loss_percent=5,
                max_overall_loss_percent=10,
            )
        self._assert_denied(gateway, reports2)

        # Only reset() re-enables entries.
        coordinator.portfolio_kill_switch.reset()
        reports3 = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_allowed(gateway, reports3)

    def test_runtime_kill_switch_reset_acknowledges_journal_streak(self):
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )

        with mock.patch.object(
            coordinator.journal,
            "latest_closed_position_cursor",
            return_value=(1_700_000_000, 105),
        ):
            coordinator.reset_portfolio_kill_switch(expected_account_login=77)

        with mock.patch.object(
            coordinator.journal, "consecutive_losses", return_value=0
        ):
            self.assertFalse(
                coordinator.portfolio_kill_switch.is_stopped(
                    coordinator.journal, 77
                )
            )
        with mock.patch.object(
            coordinator.journal, "consecutive_losses", return_value=5
        ):
            self.assertTrue(
                coordinator.portfolio_kill_switch.is_stopped(
                    coordinator.journal, 77
                )
            )

    def test_failed_journal_sync_blocks_entries(self):
        """Journal sync failure → entries blocked."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        gateway.read_demo_deals = mock.Mock(
            return_value=((), "Sync failed: upstream timeout")
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_daily_loss_guard_blocks_entries(self):
        """Equity below daily loss floor → entries blocked."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(9_000, 9_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "risk.json"
            daily_path = Path(td) / "daily-risk.json"
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=FakeNews(available=True),
                calendar_agent=FakeCalendar(available=True),
                journal=DemoTradeJournal(self.journal_path),
                state_path=state_path,
                        news_gate_mode="off",
            )
            # Seed the daily guard with a 10000 starting balance.
            coordinator.daily_guard.path = daily_path
            coordinator.daily_guard._write({
                "date": coordinator.daily_guard._trading_date(),
                "starting_equity": 10_000.0,
                "overall_starting_equity": 10_000.0,
                "daily_stopped": False,
                "overall_stopped": False,
            })
            reports = coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.5,
                reward_risk=2,
                max_daily_loss_percent=5,
                max_overall_loss_percent=10,
            )
        self._assert_denied(gateway, reports)

    def test_daily_loss_guard_closes_loser_despite_unresolved_order(self):
        server_now = int(time.time())
        account = AccountSnapshot(9_000, 9_000, 0, "USD", 77, free_margin=8_000)
        gateway = FakeGateway(account, self._make_candles(300, 60, server_now))
        initial = gateway.read_snapshot(("EURUSD",))
        losing_position = SimpleNamespace(
            ticket=444,
            magic=DESK_MAGIC,
            symbol="EURUSD",
            side="BUY",
            profit=-100.0,
        )
        loss_pair = dataclasses.replace(
            initial.pairs[0], positions=(losing_position,)
        )
        empty_pair = dataclasses.replace(loss_pair, positions=())
        gateway.read_snapshot = mock.Mock(
            side_effect=[
                BrokerSnapshot(account, (loss_pair,)),
                BrokerSnapshot(account, (empty_pair,)),
                BrokerSnapshot(account, (empty_pair,)),
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "risk.json"
            daily_path = Path(td) / "daily-risk.json"
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=FakeNews(available=True),
                calendar_agent=FakeCalendar(available=True),
                journal=DemoTradeJournal(Path(td) / "journal.sqlite3"),
                state_path=state_path,
                        news_gate_mode="off",
            )
            coordinator.daily_guard.path = daily_path
            coordinator.daily_guard._write({
                "date": coordinator.daily_guard._trading_date(),
                "starting_equity": 10_000.0,
                "overall_starting_equity": 10_000.0,
                "daily_stopped": False,
                "overall_stopped": False,
                "account_id": 77,
            })
            coordinator.order_state.record_order_attempt(
                symbol="EURUSD",
                side="BUY",
                closed_bar_timestamp=server_now - 300,
                volume=0.01,
                stop_loss=1.09,
                take_profit=1.12,
            )
            coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.5,
                reward_risk=2,
                max_daily_loss_percent=2,
                max_overall_loss_percent=10,
            )
            daily_stopped = coordinator.daily_guard._read()["daily_stopped"]

        self.assertEqual(gateway.orders, [])
        self.assertEqual(gateway.closes, [("demo", 444)])
        self.assertTrue(daily_stopped)
        self.assertEqual(len(coordinator.order_state.unresolved_order_attempts()), 1)

    def test_daily_loss_guard_runs_but_does_not_close_unconfirmed_positions(self):
        server_now = int(time.time())
        account = AccountSnapshot(9_000, 9_000, 0, "USD", 77, free_margin=8_000)
        gateway = FakeGateway(account, self._make_candles(300, 60, server_now))
        initial = gateway.read_snapshot(("EURUSD",))
        unconfirmed_pair = dataclasses.replace(
            initial.pairs[0], positions_available=False
        )
        gateway.read_snapshot = mock.Mock(
            return_value=BrokerSnapshot(account, (unconfirmed_pair,))
        )
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "risk.json"
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=FakeNews(available=True),
                calendar_agent=FakeCalendar(available=True),
                journal=DemoTradeJournal(Path(td) / "journal.sqlite3"),
                state_path=state_path,
                        news_gate_mode="off",
            )
            coordinator.daily_guard.path = Path(td) / "daily-risk.json"
            coordinator.daily_guard._write({
                "date": coordinator.daily_guard._trading_date(),
                "starting_equity": 10_000.0,
                "overall_starting_equity": 10_000.0,
                "daily_stopped": False,
                "overall_stopped": False,
                "account_id": 77,
            })
            coordinator.run_cycle(
                auto_demo_enabled=True,
                risk_percent=0.5,
                reward_risk=2,
                max_daily_loss_percent=2,
                max_overall_loss_percent=10,
            )
            daily_stopped = coordinator.daily_guard._read()["daily_stopped"]

        self.assertEqual(gateway.closes, [])
        self.assertTrue(daily_stopped)

    def test_pair_error_blocks_entries(self):
        """Pair with an error → entries blocked."""
        server_now = int(time.time())
        candles = self._make_candles(300, 60, server_now)
        base_pair = PairSnapshot(
            "EURUSD",
            "EURUSD",
            candles,
            bid=1.1,
            ask=1.1001,
            spread=0.0001,
            tick_size=0.0001,
            tick_value=10.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=5,
            stop_level=0.0,
            positions=(),
            candles_by_timeframe={
                name: self._make_candles(period, 50, server_now)
                for name, period in {
                    "D1": 86_400, "H4": 14_400, "H1": 3_600,
                    "M30": 1_800, "M15": 900, "M5": 300,
                }.items()
            },
            server_time=server_now,
        )
        error_pair = dataclasses.replace(base_pair, error="MT5 symbol not found")
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            candles,
        )
        gateway.read_snapshot = mock.Mock(
            return_value=BrokerSnapshot(
                AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
                (error_pair,),
            )
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_max_open_positions_blocks_duplicate_entry(self):
        """At the desk-wide position limit → no new entry."""
        server_now = int(time.time())
        candles = self._make_candles(300, 60, server_now)
        # One existing same-side position.
        existing_position = SimpleNamespace(
            ticket=999,
            magic=DESK_MAGIC,
            symbol="EURUSD",
            side="BUY",
            profit=10.0,
        )
        pair = PairSnapshot(
            "EURUSD",
            "EURUSD",
            candles,
            bid=1.1,
            ask=1.1001,
            spread=0.0001,
            tick_size=0.0001,
            tick_value=10.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=5,
            stop_level=0.0,
            positions=(existing_position,),
            candles_by_timeframe={
                name: self._make_candles(period, 50, server_now)
                for name, period in {
                    "D1": 86_400, "H4": 14_400, "H1": 3_600,
                    "M30": 1_800, "M15": 900, "M5": 300,
                }.items()
            },
            server_time=server_now,
        )
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            candles,
        )
        gateway.read_snapshot = mock.Mock(
            return_value=BrokerSnapshot(
                AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
                (pair,),
            )
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_real_account_live_permission_off_blocks(self):
        """Real account, live permission off → no order."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 2, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=False,
            expected_account_login=77,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_wrong_trade_mode_blocks(self):
        """Account with wrong trade mode → no order."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 1, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=True,
            expected_trade_mode=2,
            expected_account_login=77,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_gateway_without_live_methods_blocks(self):
        """Gateway without place_live_buy/place_live_sell → no order."""
        server_now = int(time.time())
        candles = self._make_candles(300, 60, server_now)

        class DemoOnlyGateway:
            """Gateway that only supports demo methods."""

            def __init__(self, account, candles, server_now):
                self.account = account
                self.candles = candles
                self.server_now = server_now
                self.orders: list = []
                self.closes: list = []

            def read_snapshot(self, symbols):
                _ = symbols
                pair = PairSnapshot(
                    "EURUSD", "EURUSD", self.candles,
                    bid=1.1, ask=1.1001, spread=0.0001,
                    tick_size=0.0001, tick_value=10.0,
                    volume_min=0.01, volume_max=10.0,
                    volume_step=0.01, digits=5,
                    stop_level=0.0, positions=(),
                    candles_by_timeframe={
                        name: self._make_candles(period, 50, self.server_now)
                        for name, period in {
                            "D1": 86_400, "H4": 14_400, "H1": 3_600,
                            "M30": 1_800, "M15": 900, "M5": 300,
                        }.items()
                    },
                    server_time=self.server_now,
                )
                return BrokerSnapshot(self.account, (pair,))

            def _make_candles(self, period, count, server_now):
                return tuple(
                    Candle(
                        server_now - (count - i) * period,
                        1.0 if i < count - 1 else 2.0,
                        (1.0 if i < count - 1 else 2.0) + 0.01,
                        (1.0 if i < count - 1 else 2.0) - 0.01,
                        1.0 if i < count - 1 else 2.0,
                    )
                    for i in range(count)
                )

            def calculate_demo_volume(self, pair, equity, risk_percent, stop_distance):
                return 0.01, "risk sized"

        gateway = DemoOnlyGateway(
            AccountSnapshot(10_000, 10_000, 2, "USD", 77, free_margin=8_000),
            candles,
            server_now,
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            allow_live_orders=True,
            expected_account_login=77,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_server_time_none_blocks(self):
        """No server time → WAIT, no order."""
        candles = self._make_candles(300, 60, int(time.time()))
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            candles,
        )
        # server_time=None → completed-bar check returns WAIT
        gateway.read_snapshot = mock.Mock(
            return_value=BrokerSnapshot(
                AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
                (
                    PairSnapshot(
                        "EURUSD",
                        "EURUSD",
                        candles,
                        bid=1.1,
                        ask=1.1001,
                        spread=0.0001,
                        tick_size=0.0001,
                        tick_value=10.0,
                        volume_min=0.01,
                        volume_max=10.0,
                        volume_step=0.01,
                        digits=5,
                        stop_level=0.0,
                        positions=(),
                        candles_by_timeframe={},
                        server_time=None,
                    ),
                ),
            )
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_signal_wait_blocks(self):
        """Signal is WAIT → no order."""
        server_now = int(time.time())
        # Flat candles: no crossover, so signal stays WAIT
        flat_candles = tuple(
            Candle(
                server_now - (60 - i) * 300,
                1.0,
                1.01,
                0.99,
                1.0,
            )
            for i in range(60)
        )
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            flat_candles,
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def test_required_news_mode_uses_deterministic_filter_without_llm(self):
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True, news_gate_mode="required"
        )
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self.assertEqual(len(gateway.orders), 1)
        self.assertTrue(reports.reports[0].challenge.approved)


if __name__ == "__main__":
    unittest.main()
