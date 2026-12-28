"""Integration tests for the per-symbol playbook annotations and the opt-in
shared EA filter gate inside ``DeskAgentCoordinator``.

Everything is offline: fake gateway, real SQLite journal in a temp directory,
a frozen UTC clock, no MT5, no network and no Tkinter.
"""
from __future__ import annotations

import contextlib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import desk_runtime
from agent_debate import DebateVerdict
from desk_agents import (
    CalendarEvent,
    Candle,
    Challenge,
    NewsItem,
    PairAnalysis,
    PairResearchAgent,
)
from desk_journal import DemoTradeJournal
from desk_runtime import DeskAgentCoordinator
from desk_strategy import BASELINE_STRATEGY
from desk_strategy_playbook import (
    symbol_playbook,
)
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    PairSnapshot,
    PositionSnapshot,
)

ROOT = Path(__file__).resolve().parents[1]

# 2024-01-01 was a Monday.
WEDNESDAY = int(datetime(2024, 1, 3, 10, 0, tzinfo=timezone.utc).timestamp())
FRIDAY_LATE = int(datetime(2024, 1, 5, 21, 0, tzinfo=timezone.utc).timestamp())
SATURDAY = int(datetime(2024, 1, 6, 10, 0, tzinfo=timezone.utc).timestamp())


class _Gateway:
    """Fake broker with a configurable spread and optional desk positions."""

    def __init__(self, *, spread: float = 0.0001, positions=()):
        self.orders: list[str] = []
        self.closes: list[int] = []
        self.calls = 0
        self.spread = spread
        self.positions = tuple(positions)

    def read_snapshot(self, symbols) -> BrokerSnapshot:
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
            bid=1.1, ask=1.1 + self.spread, spread=self.spread,
            tick_size=0.0001, tick_value=10.0,
            volume_min=0.01, volume_max=10.0, volume_step=0.01,
            digits=5, stop_level=0.0, positions=self.positions,
            candles_by_timeframe=timeframes, server_time=server_now,
        )
        account = AccountSnapshot(10_000, 10_000, 0, "USD", 77, free_margin=10_000)
        return BrokerSnapshot(account, (pair,))

    def calculate_demo_volume(self, pair, equity, risk_percent, stop_distance):
        del pair, equity, risk_percent, stop_distance
        return 0.01, "risk sized"

    def place_demo_buy(self, pair, analysis, *, risk_percent, reward_risk):
        del pair, analysis, risk_percent, reward_risk
        self.orders.append("buy")
        return "BUY EURUSD filled; ticket 345, volume 0.01."

    def place_demo_sell(self, pair, analysis, *, risk_percent, reward_risk):
        del pair, analysis, risk_percent, reward_risk
        self.orders.append("sell")
        return "SELL EURUSD filled; ticket 346, volume 0.01."

    def close_demo_position(self, ticket, symbol, volume=None):
        del symbol, volume
        self.closes.append(ticket)
        return "closed"


class _News:
    def __init__(self, clock):
        self._clock = clock

    def fetch(self):
        item = NewsItem(
            timestamp=int(self._clock()),
            source="Finnhub",
            headline="Forex markets update",
            summary="",
            url="https://example.test/news",
        )
        return [item], "Finnhub: 1 Forex headline(s) retrieved."


class _Calendar:
    def __init__(self, events):
        self._events = events

    def fetch(self):
        events = tuple(self._events())
        return events, f"FinanceCalendar: {len(events)} high-impact event(s)."


def _analysis(
    signal: str = "BUY",
    *,
    atr: float | None = 0.001,
    strategy_id: str = BASELINE_STRATEGY,
) -> PairAnalysis:
    return PairAnalysis(
        symbol="EURUSD",
        signal=signal,
        close=1.1,
        fast_sma=1.1,
        slow_sma=1.09,
        rsi=55.0,
        atr=atr,
        stop_distance=0.002,
        session="London",
        reason="M5 trend alignment",
        confluence_score=0.85,
        strategy_id=strategy_id,
    )


def _high_impact_event(timestamp: int) -> CalendarEvent:
    return CalendarEvent(
        timestamp=timestamp,
        country="US",
        impact="high",
        event="US CPI",
        actual="",
        estimate="",
        previous="",
        all_day=False,
    )


class Harness(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.clock = WEDNESDAY
        self.events: tuple[CalendarEvent, ...] = ()
        # Freeze desk_runtime's clock only. cycle time, session windows and
        # the durable per-setup UTC date must all come from this one instant.
        patcher = mock.patch.object(
            desk_runtime, "time",
            SimpleNamespace(time=lambda: float(self.clock)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _coordinator(self, **overrides) -> DeskAgentCoordinator:
        options = dict(
            gateway=_Gateway(),
            news_agent=_News(lambda: self.clock),
            calendar_agent=_Calendar(lambda: self.events),
            journal=DemoTradeJournal(self.root / "journal.sqlite3"),
            state_path=self.root / "risk.json",
            news_gate_mode="off",
        )
        options.update(overrides)
        return DeskAgentCoordinator(**options)

    def _force_signal(self, stack, coordinator, **analysis_overrides):
        stack.enter_context(mock.patch.object(
            PairResearchAgent, "analyze",
            return_value=_analysis(**analysis_overrides),
        ))
        stack.enter_context(mock.patch.object(
            coordinator.challenge_agent, "review",
            return_value=Challenge(True, "APPROVED", ()),
        ))
        stack.enter_context(mock.patch.object(
            desk_runtime, "debate_signal",
            return_value=DebateVerdict(True, "test verdict"),
        ))

    @staticmethod
    def _run(coordinator: DeskAgentCoordinator):
        return coordinator.run_cycle(
            auto_demo_enabled=True,
            risk_percent=0.25,
            reward_risk=2.0,
            max_daily_loss_percent=2.0,
        )

    def _count(self, coordinator, *, setup_id=BASELINE_STRATEGY, symbol="EURUSD") -> int:
        key = coordinator._shared_filter_key(
            utc_now=datetime.fromtimestamp(self.clock, timezone.utc),
            account_login=77,
            symbol=symbol,
            setup_id=setup_id,
        )
        return coordinator.daily_setup_trade_cap.count(**key)


# --------------------------------------------------------------------------- #
# Per-symbol playbook ownership and config defaults
# --------------------------------------------------------------------------- #

class SharedFilterGateTests(Harness):
    def test_clean_weekday_places_order_and_records_one_attempt(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy"])
        self.assertNotIn("BLOCKED", cycle.reports[0].action)
        self.assertEqual(self._count(coordinator), 1)

    def test_third_attempt_in_one_utc_day_is_blocked_by_the_cap(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            self._run(coordinator)
            self._run(coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy", "buy"])
        self.assertIn("shared filters", cycle.reports[0].action)
        self.assertIn("daily cap", cycle.reports[0].action)
        self.assertEqual(self._count(coordinator), 2)

    def test_late_friday_blocks_new_entries(self):
        self.clock = FRIDAY_LATE
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("Friday", cycle.reports[0].action)

    def test_weekend_blocks_new_entries(self):
        self.clock = SATURDAY
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("Weekend", cycle.reports[0].action)

    def test_high_impact_news_blackout_blocks_new_entries(self):
        self.events = (_high_impact_event(WEDNESDAY),)
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("news blackout", cycle.reports[0].action)

    def test_extreme_spread_blocks_new_entries(self):
        coordinator = self._coordinator(
            gateway=_Gateway(spread=0.0005), enforce_shared_filters=True
        )
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("Spread/ATR", cycle.reports[0].action)

    def test_missing_atr_fails_closed(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator, atr=None)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("spread and ATR", cycle.reports[0].action)

    def test_unknown_atr_percentile_fails_closed(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                coordinator, "_shared_filter_atr_percentile", return_value=None
            ))
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("ATR percentile is unavailable", cycle.reports[0].action)

    def test_unreadable_counter_fails_closed(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                coordinator.daily_setup_trade_cap, "count",
                side_effect=OSError("db locked"),
            ))
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("could not be read", cycle.reports[0].action)

    def test_missing_counter_store_fails_closed(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        coordinator.daily_setup_trade_cap = None
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("unavailable", cycle.reports[0].action)

    def test_unwritable_counter_blocks_the_order(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                coordinator.daily_setup_trade_cap, "record",
                side_effect=OSError("disk full"),
            ))
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("could not be recorded", cycle.reports[0].action)
        self.assertIn("BLOCKED", cycle.reports[0].action)

    def test_disabled_gate_ignores_late_friday(self):
        self.clock = FRIDAY_LATE
        coordinator = self._coordinator()
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy"])
        self.assertNotIn("shared filters", cycle.reports[0].action)

    def test_gate_still_allows_opposite_side_position_management(self):
        self.clock = FRIDAY_LATE
        position = PositionSnapshot(
            ticket=999, symbol="EURUSD", side="SELL", volume=0.01,
            stop_loss=0.0, take_profit=0.0, profit=1.0, magic=DESK_MAGIC,
        )
        gateway = _Gateway(positions=(position,))
        coordinator = self._coordinator(
            gateway=gateway, enforce_shared_filters=True
        )
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            self._run(coordinator)
        self.assertIn(999, gateway.closes, "closes must never be gated")
        self.assertEqual(gateway.orders, [])

    def test_setup_id_is_the_governed_strategy_not_a_hypothesis(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator, strategy_id="trend_breakout")
            self._run(coordinator)
        self.assertEqual(
            self._count(coordinator, setup_id="trend_breakout"), 1
        )
        for hypothesis_id in symbol_playbook("EURUSD").strategy_ids:
            self.assertEqual(
                self._count(coordinator, setup_id=hypothesis_id), 0
            )

    def test_counter_is_keyed_by_the_cycle_utc_date(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        key = coordinator._shared_filter_key(
            utc_now=datetime.fromtimestamp(FRIDAY_LATE, timezone.utc),
            account_login=77,
            symbol=" eurusd ",
            setup_id="mtf_sma_baseline",
        )
        self.assertEqual(key["trade_date"], "2024-01-05")
        self.assertEqual(key["account_login"], 77)
        self.assertEqual(key["symbol"], "EURUSD")

    def test_gate_does_not_halt_automation_status(self):
        self.clock = FRIDAY_LATE
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertIn("Automation active", cycle.bot_status)

    def test_deterministic_veto_still_takes_priority(self):
        coordinator = self._coordinator(enforce_shared_filters=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                PairResearchAgent, "analyze", return_value=_analysis()
            ))
            stack.enter_context(mock.patch.object(
                coordinator.challenge_agent, "review",
                return_value=Challenge(False, "BLOCKED", ("deterministic veto",)),
            ))
            stack.enter_context(mock.patch.object(
                desk_runtime, "debate_signal",
                return_value=DebateVerdict(True, "test verdict"),
            ))
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("deterministic veto", cycle.reports[0].action)
        self.assertEqual(self._count(coordinator), 0)


# --------------------------------------------------------------------------- #
# Advisory playbook signal annotations
# --------------------------------------------------------------------------- #
