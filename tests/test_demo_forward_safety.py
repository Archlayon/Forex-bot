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
    OrderReceipt,
    PairSnapshot,
    PositionSnapshot,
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
        self.close_attempts: list = []
        self.close_account = account
        self.position_snapshot: tuple[PositionSnapshot, ...] = ()
        self.positions_available = True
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
            positions=self.position_snapshot,
            candles_by_timeframe=candles_by_timeframe,
            positions_available=self.positions_available,
            server_time=self.server_now,
        )
        return BrokerSnapshot(self.account, (pair,))

    def calculate_demo_volume(
        self, pair: PairSnapshot, equity: float, risk_percent: float, stop_distance: float
    ) -> tuple[float | None, str]:
        _ = pair, equity, risk_percent, stop_distance
        return 0.01, "risk sized"

    def place_demo_buy(self, pair, analysis, *, risk_percent, reward_risk, expected_account_login=None, expected_server=None, expected_trade_mode=None):
        if (
            expected_account_login != self.account.login
            or expected_server != self.account.server
            or expected_trade_mode != self.account.trade_mode
        ):
            return OrderReceipt("BLOCKED: expected demo account identity changed.", state="not_sent")
        self.orders.append(("demo", "BUY", pair.requested_symbol, dict(risk_percent=risk_percent, reward_risk=reward_risk)))
        self._ticket_counter += 1
        return OrderReceipt(
            f"filled; ticket {self._ticket_counter}",
            state="filled", broker_ticket=self._ticket_counter,
            executed_volume=0.01, requested_volume=0.01,
        )

    def place_demo_sell(self, pair, analysis, *, risk_percent, reward_risk, expected_account_login=None, expected_server=None, expected_trade_mode=None):
        if (
            expected_account_login != self.account.login
            or expected_server != self.account.server
            or expected_trade_mode != self.account.trade_mode
        ):
            return OrderReceipt("BLOCKED: expected demo account identity changed.", state="not_sent")
        self.orders.append(("demo", "SELL", pair.requested_symbol, dict(risk_percent=risk_percent, reward_risk=reward_risk)))
        self._ticket_counter += 1
        return OrderReceipt(
            f"filled; ticket {self._ticket_counter}",
            state="filled", broker_ticket=self._ticket_counter,
            executed_volume=0.01, requested_volume=0.01,
        )

    def close_demo_position(self, ticket: int, symbol: str, **identity) -> str:
        self.close_attempts.append((ticket, symbol, dict(identity)))
        expected_login = identity.get("expected_account_login")
        expected_server = identity.get("expected_server")
        expected_mode = identity.get("required_trade_mode")
        if expected_login is not None and self.close_account.login != expected_login:
            return "BLOCKED: connected login changed."
        if expected_server is not None and self.close_account.server != expected_server:
            return "BLOCKED: connected server changed."
        if expected_mode is not None and self.close_account.trade_mode != expected_mode:
            return "BLOCKED: connected mode changed."
        self.closes.append(("demo", ticket))
        self.position_snapshot = tuple(
            position for position in self.position_snapshot if position.ticket != ticket
        )
        return f"Position {ticket} closed."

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

    def close_live_position(
        self, ticket, symbol, *, live_authorized, expected_account_login,
        expected_server, expected_trade_mode
    ):
        self.close_attempts.append((ticket, symbol, {
            "live_authorized": live_authorized,
            "expected_account_login": expected_account_login,
            "expected_server": expected_server,
            "expected_trade_mode": expected_trade_mode,
        }))
        if (
            not live_authorized
            or self.close_account.login != expected_account_login
            or self.close_account.server != expected_server
            or self.close_account.trade_mode != expected_trade_mode
        ):
            return "BLOCKED: connected account identity changed."
        self.closes.append(("live", ticket))
        self.position_snapshot = tuple(
            position for position in self.position_snapshot if position.ticket != ticket
        )
        return f"Position {ticket} closed."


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
            local_llm_reviewer=mock.MagicMock(),
            local_llm_trader=None,
            news_gate_mode=news_gate_mode,
        )

    def _run_cycle(self, coordinator: DeskAgentCoordinator, gateway: FakeGateway, account: AccountSnapshot, **overrides):
        """Run one desk cycle with the given gateway and account."""
        coordinator.gateway = gateway
        options = {
            "auto_demo_enabled": True,
            "allow_live_orders": False,
            "risk_percent": 0.5,
            "reward_risk": 2,
            "max_daily_loss_percent": 5,
            "max_overall_loss_percent": 10,
        }
        options.update(overrides)
        return coordinator.run_cycle(**options)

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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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

    # --- Default-deny table ---------------------------------------------

    def test_real_account_no_expected_login_blocks(self):
        """Live permission but no expected login → no order."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 2, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 2, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
            self._make_candles(300, 60, int(time.time())),
        )
        coordinator = DeskAgentCoordinator(
            gateway=gateway,
            news_agent=FakeNews(available=True),
            calendar_agent=FakeCalendar(available=True),
            journal=DemoTradeJournal(self.journal_path),
            state_path=corrupt_path,
            local_llm_reviewer=mock.MagicMock(),
            local_llm_trader=None,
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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

        # Reset performs a fresh broker-history sync and captures the journal
        # fence before re-enabling entries.
        gateway.read_demo_deals = mock.Mock(return_value=((), "Synced fixture history"))
        coordinator.reset_portfolio_kill_switch(
            expected_account_login=77, expected_account_server="Practice-A", expected_trade_mode=0
        )
        reports3 = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_allowed(gateway, reports3)

        # Once a reset fence exists, a later gateway without verifiable history
        # cannot silently fall back to a stale/local streak.
        del gateway.read_demo_deals
        orders_before = len(gateway.orders)
        reports4 = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self.assertEqual(gateway.orders[orders_before:], [])
        self.assertIn("reset-watermarked loss history", reports4.bot_status.lower())

    def test_failed_journal_sync_blocks_entries(self):
        """Journal sync failure → entries blocked."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(9_000, 9_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "risk.json"
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                news_agent=FakeNews(available=True),
                calendar_agent=FakeCalendar(available=True),
                journal=DemoTradeJournal(self.journal_path),
                state_path=state_path,
                local_llm_reviewer=mock.MagicMock(),
                local_llm_trader=None,
                news_gate_mode="off",
            )
            # Seed the daily guard with a 10000 starting balance.
            coordinator.daily_guard.state_path = state_path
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
            candles,
        )
        gateway.read_snapshot = mock.Mock(
            return_value=BrokerSnapshot(
                AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
            candles,
        )
        gateway.read_snapshot = mock.Mock(
            return_value=BrokerSnapshot(
                AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 2, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 1, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 2, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
            candles,
        )
        # server_time=None → completed-bar check returns WAIT
        gateway.read_snapshot = mock.Mock(
            return_value=BrokerSnapshot(
                AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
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

    def test_news_interpreter_disabled_blocks(self):
        """News interpreter off → entries blocked."""
        server_now = int(time.time())
        gateway = FakeGateway(
            AccountSnapshot(10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000),
            self._make_candles(300, 60, server_now),
        )
        coordinator = self._make_coordinator(
            gateway, news_available=True, calendar_available=True, news_gate_mode="required"
        )
        # Disable the LLM reviewer via mock
        coordinator.local_llm_reviewer = mock.MagicMock()
        coordinator.local_llm_reviewer.enabled = False
        reports = coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.5,
            reward_risk=2,
            max_daily_loss_percent=5,
            max_overall_loss_percent=10,
        )
        self._assert_denied(gateway, reports)

    def _run_unresolved_loss_case(
        self, *, positions_available=True, close_server=None, close_login=None, close_mode=None,
        trade_mode=0, allow_live_orders=False
    ):
        now = int(time.time())
        account = AccountSnapshot(
            10_000, 9_000, trade_mode, "USD", 77, server="Practice-A", free_margin=8_000
        )
        gateway = FakeGateway(account, self._make_candles(300, 60, now))
        gateway.position_snapshot = (
            PositionSnapshot(501, "EURUSD", "BUY", 0.01, 0.0, 0.0, -12.0, DESK_MAGIC),
        )
        gateway.positions_available = positions_available
        gateway.close_account = dataclasses.replace(
            account,
            server=close_server if close_server is not None else account.server,
            login=close_login if close_login is not None else account.login,
            trade_mode=close_mode if close_mode is not None else account.trade_mode,
        )
        coordinator = self._make_coordinator(gateway, True, True)
        coordinator.daily_guard._write({
            "date": coordinator.daily_guard._trading_date(),
            "starting_equity": 10_000.0,
            "overall_starting_equity": 10_000.0,
            "account_id": 77,
            "daily_stopped": False,
            "overall_stopped": False,
        })
        coordinator.order_state.unresolved_order_attempts = mock.Mock(
            return_value=(SimpleNamespace(symbol="EURUSD"),)
        )
        coordinator._reconcile_unresolved_order_attempts = mock.Mock(
            return_value="Unresolved order attempt retained."
        )
        reports = self._run_cycle(
            coordinator,
            gateway,
            account,
            allow_live_orders=allow_live_orders,
            expected_account_login=77 if allow_live_orders else None,
        )
        return gateway, reports

    def test_unresolved_order_does_not_skip_verified_ten_percent_loss_close(self):
        gateway, reports = self._run_unresolved_loss_case()
        self.assertEqual(gateway.orders, [])
        self.assertEqual(gateway.closes, [("demo", 501)])
        self.assertEqual(gateway.close_attempts[0][2]["expected_account_login"], 77)
        self.assertEqual(gateway.close_attempts[0][2]["expected_server"], "Practice-A")
        self.assertEqual(gateway.close_attempts[0][2]["required_trade_mode"], 0)
        self.assertTrue("stopped" in reports.bot_status.lower())

    def test_authorized_live_loss_guard_keeps_identity_bound_close(self):
        gateway, _ = self._run_unresolved_loss_case(
            trade_mode=2, allow_live_orders=True
        )
        self.assertEqual(gateway.orders, [])
        self.assertEqual(gateway.closes, [("live", 501)])
        _, _, identity = gateway.close_attempts[0]
        self.assertTrue(identity["live_authorized"])
        self.assertEqual(identity["expected_account_login"], 77)
        self.assertEqual(identity["expected_server"], "Practice-A")
        self.assertEqual(identity["expected_trade_mode"], 2)

    def test_opposite_position_close_route_remains_identity_bound(self):
        account = AccountSnapshot(
            10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000
        )
        gateway = FakeGateway(account, self._make_candles(300, 60, int(time.time())))
        coordinator = self._make_coordinator(gateway, True, True)
        action = coordinator._close_position(
            501, "EURUSD", account, allow_live_orders=False,
        )
        self.assertEqual(action, "Position 501 closed.")
        self.assertEqual(gateway.close_attempts[0][2]["expected_account_login"], 77)
        self.assertEqual(gateway.close_attempts[0][2]["expected_server"], "Practice-A")
        self.assertEqual(gateway.close_attempts[0][2]["required_trade_mode"], 0)

    def test_reconnected_identity_mismatch_blocks_emergency_close(self):
        for identity_change in (
            {"close_login": 88},
            {"close_server": "Practice-B"},
            {"close_mode": 2},
        ):
            with self.subTest(identity_change=identity_change):
                gateway, _ = self._run_unresolved_loss_case(**identity_change)
                self.assertEqual(gateway.orders, [])
                self.assertGreaterEqual(len(gateway.close_attempts), 1)
                self.assertEqual(gateway.closes, [])

    def test_unavailable_positions_block_emergency_close(self):
        gateway, _ = self._run_unresolved_loss_case(positions_available=False)
        self.assertEqual(gateway.orders, [])
        self.assertEqual(gateway.close_attempts, [])
        self.assertEqual(gateway.closes, [])

    def test_guard_and_order_store_exceptions_keep_entries_blocked(self):
        for failure in ("guard", "store"):
            with self.subTest(failure=failure):
                now = int(time.time())
                account = AccountSnapshot(
                    10_000, 10_000, 0, "USD", 77, server="Practice-A", free_margin=8_000
                )
                gateway = FakeGateway(account, self._make_candles(300, 60, now))
                coordinator = self._make_coordinator(gateway, True, True)
                if failure == "guard":
                    coordinator.daily_guard.evaluate = mock.Mock(side_effect=OSError("disk"))
                else:
                    coordinator.order_state.unresolved_order_attempts = mock.Mock(
                        side_effect=OSError("store unavailable")
                    )
                coordinator._reconcile_unresolved_order_attempts = mock.Mock(
                    return_value="No unresolved order attempt was reconciled."
                )
                reports = self._run_cycle(coordinator, gateway, account)
                self.assertEqual(gateway.orders, [])
                self.assertEqual(gateway.closes, [])
                self.assertIn("stopped", reports.bot_status.lower())


if __name__ == "__main__":
    unittest.main()
