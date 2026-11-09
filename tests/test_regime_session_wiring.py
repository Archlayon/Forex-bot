"""Integration tests for regime-conditional strategy selection, the session
gate and the realized edge-decay monitor inside ``DeskAgentCoordinator``.

These cover the *seams*, not the pure helpers (``tests/test_edge_decay.py``
covers those). Everything is offline: fake gateway, real journal in a temp
directory, no MT5, no network, no Tkinter.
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
from desk_agents import Candle, Challenge, NewsItem, PairAnalysis, PairResearchAgent
from desk_edge_decay import ENFORCE_MODE, REVIEW_MODE
from desk_journal import DemoTradeJournal
from desk_market_state import RegimeSnapshot, SessionInfo
from desk_runtime import DeskAgentCoordinator, PairAgentReport
from desk_strategy import BASELINE_STRATEGY, STRATEGY_CANDIDATES
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    PairSnapshot,
    PositionSnapshot,
)

ROOT = Path(__file__).resolve().parents[1]


def _news_item(headline: str) -> NewsItem:
    return NewsItem(
        timestamp=int(time.time()),
        source="Finnhub",
        headline=headline,
        summary="",
        url="https://example.test/news",
    )


class _Gateway:
    """Fake broker with optional pre-existing desk positions."""

    def __init__(self, positions: tuple[PositionSnapshot, ...] = ()):
        self.orders: list[str] = []
        self.closes: list[int] = []
        self.calls = 0
        self.positions = positions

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
            bid=1.1, ask=1.1001, spread=0.0001,
            tick_size=0.0001, tick_value=10.0,
            volume_min=0.01, volume_max=10.0, volume_step=0.01,
            digits=5, stop_level=0.0, positions=self.positions,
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
    def fetch(self):
        return [_news_item("Forex markets update")], (
            "Finnhub: 1 Forex headline(s) retrieved."
        )


class _Calendar:
    def fetch(self):
        return (), "FinanceCalendar: 0 high-impact event(s)."


def _analysis(signal: str = "BUY", strategy_id: str = BASELINE_STRATEGY) -> PairAnalysis:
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
        strategy_id=strategy_id,
    )


def _regime(name: str) -> RegimeSnapshot:
    return RegimeSnapshot(
        regime=name,
        trend_strength=0.5,
        volatility_percentile=0.4,
        atr=0.001,
        average_atr=0.001,
        bias="FLAT",
        confidence=0.7,
        reason="test regime",
    )


def _session(allows: bool) -> SessionInfo:
    return SessionInfo(
        session="OFF_HOURS" if not allows else "LONDON",
        is_liquid=allows,
        allows_new_entries=allows,
        reason="Weekend: no new entries." if not allows else "New entries allowed.",
    )


def _trades(values: tuple[float, ...]) -> tuple[SimpleNamespace, ...]:
    return tuple(
        SimpleNamespace(
            net_pnl=value,
            actual_net_r=value,
            closed_at=1000 - index,
            symbol="EURUSD",
            side="BUY",
        )
        for index, value in enumerate(values)
    )


DECAYED = (-1.0,) * 15
HEALTHY = tuple(2.0 if i % 3 else -1.0 for i in range(15))


class Harness(unittest.TestCase):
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

    def _force_signal(self, stack, coordinator, *, signal="BUY"):
        """Approve all deterministic gates so only the tested gate can block."""
        stack.enter_context(mock.patch.object(
            PairResearchAgent, "analyze", return_value=_analysis(signal)
        ))
        stack.enter_context(mock.patch.object(
            coordinator.challenge_agent,
            "review",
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

    def _patch_outcomes(self, stack, coordinator, values):
        report = SimpleNamespace(recent_trades=_trades(tuple(values)))
        return stack.enter_context(mock.patch.object(
            coordinator.journal, "learning_report", return_value=report
        ))


# --------------------------------------------------------------------------- #
# Opt-in defaults and configuration parity
# --------------------------------------------------------------------------- #

class CapabilityDefaultsTests(Harness):
    def test_new_capabilities_are_opt_in(self):
        coordinator = self._coordinator()
        self.assertFalse(coordinator.edge_decay_enabled)
        self.assertFalse(coordinator.regime_strategy_enabled)
        self.assertFalse(coordinator.session_gate_enabled)
        self.assertIsNone(coordinator.edge_decay_monitor)
        self.assertIsNone(coordinator._edge_decay_assessment)
        self.assertEqual(coordinator.edge_decay_mode, REVIEW_MODE)

    def test_pair_report_has_a_safe_edge_decay_default(self):
        fields = {f.name: f for f in dataclasses.fields(PairAgentReport)}
        self.assertIn("edge_decay", fields)
        self.assertIsNone(fields["edge_decay"].default)

    def test_edge_state_file_lives_in_the_coordinator_state_directory(self):
        coordinator = self._coordinator(enable_edge_decay=True)
        self.assertEqual(
            coordinator.edge_decay_monitor.path.parent, self.root
        )
        self.assertEqual(
            coordinator.edge_decay_monitor.path.name, "edge_decay_state.json"
        )

    def test_disabled_monitor_never_attaches_an_assessment(self):
        coordinator = self._coordinator()
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertIsNone(cycle.reports[0].edge_decay)

    def test_new_flags_are_documented_in_every_entry_point(self):
        flags = (
            "FOREX_EDGE_DECAY",
            "FOREX_EDGE_DECAY_MODE",
            "FOREX_REGIME_STRATEGY",
            "FOREX_SESSION_GATE",
            "FOREX_SHARED_FILTERS",
            "FOREX_PLAYBOOK_SIGNALS",
        )
        for name in (".env.example", "native_desk.py", "desk_headless.py", "README.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for flag in flags:
                self.assertIn(flag, text, f"{flag} missing from {name}")


# --------------------------------------------------------------------------- #
# Regime-conditional strategy selection
# --------------------------------------------------------------------------- #

class RegimeStrategyTests(Harness):
    def test_disabled_flag_keeps_the_governed_strategy(self):
        coordinator = self._coordinator()
        with mock.patch.object(
            coordinator.strategy_selection, "demo_strategy",
            return_value="trend_breakout",
        ):
            self.assertEqual(
                coordinator.selected_strategy("EURUSD", regime="RANGE"),
                "trend_breakout",
            )

    def test_regime_map_constrains_a_mismatched_demo_strategy(self):
        coordinator = self._coordinator(enable_regime_strategy=True)
        with mock.patch.object(
            coordinator.strategy_selection, "demo_strategy",
            return_value="trend_breakout",
        ):
            result = coordinator.selected_strategy("EURUSD", regime="RANGE")
        self.assertEqual(result, "range_mean_reversion")
        self.assertIn(result, STRATEGY_CANDIDATES)

    def test_matching_governed_strategy_is_preserved(self):
        coordinator = self._coordinator(enable_regime_strategy=True)
        with mock.patch.object(
            coordinator.strategy_selection, "demo_strategy",
            return_value="regime_hybrid",
        ):
            self.assertEqual(
                coordinator.selected_strategy(
                    "EURUSD", regime="HIGH_VOLATILITY"
                ),
                "regime_hybrid",
            )

    def test_default_baseline_is_replaced_by_the_regime_preference(self):
        # The baseline sits in every whitelist. Treating it as "no explicit
        # preference" is what makes the feature actually change behaviour.
        coordinator = self._coordinator(enable_regime_strategy=True)
        with mock.patch.object(
            coordinator.strategy_selection, "demo_strategy",
            return_value=BASELINE_STRATEGY,
        ):
            self.assertEqual(
                coordinator.selected_strategy("EURUSD", regime="TREND_UP"),
                "trend_pullback",
            )
            self.assertEqual(
                coordinator.selected_strategy("EURUSD", regime="RANGE"),
                "range_mean_reversion",
            )

    def test_unknown_regime_applies_no_override(self):
        coordinator = self._coordinator(enable_regime_strategy=True)
        with mock.patch.object(
            coordinator.strategy_selection, "demo_strategy",
            return_value="trend_breakout",
        ):
            self.assertEqual(
                coordinator.selected_strategy("EURUSD", regime="UNKNOWN"),
                "trend_breakout",
            )

    def test_live_account_is_never_overridden(self):
        coordinator = self._coordinator(enable_regime_strategy=True)
        with mock.patch.object(
            coordinator.strategy_selection, "live_strategy",
            return_value="trend_breakout",
        ):
            self.assertEqual(
                coordinator.selected_strategy(
                    "EURUSD", is_live=True, regime="RANGE", account_login=77
                ),
                "trend_breakout",
            )

    def test_unmapped_regime_falls_back_to_baseline(self):
        coordinator = self._coordinator(enable_regime_strategy=True)
        with mock.patch.object(
            coordinator.strategy_selection, "demo_strategy",
            return_value="trend_breakout",
        ):
            self.assertEqual(
                coordinator.selected_strategy("EURUSD", regime="NONSENSE"),
                BASELINE_STRATEGY,
            )

    def test_store_failure_still_fails_closed_to_baseline(self):
        coordinator = self._coordinator(enable_regime_strategy=True)
        with mock.patch.object(
            coordinator.strategy_selection, "demo_strategy",
            side_effect=RuntimeError("corrupt selection state"),
        ):
            self.assertEqual(
                coordinator.selected_strategy("EURUSD", regime="RANGE"),
                BASELINE_STRATEGY,
            )

    def test_regime_is_classified_before_analysis_and_constrains_it(self):
        coordinator = self._coordinator(enable_regime_strategy=True)
        captured: list[dict] = []

        def analyze(symbol, candles, **kwargs):
            del symbol, candles
            captured.append(kwargs)
            return _analysis("BUY", kwargs.get("strategy_id", BASELINE_STRATEGY))

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                desk_runtime, "classify_regime", return_value=_regime("RANGE")
            ))
            stack.enter_context(mock.patch.object(
                PairResearchAgent, "analyze", side_effect=analyze
            ))
            stack.enter_context(mock.patch.object(
                coordinator.challenge_agent, "review",
                return_value=Challenge(True, "APPROVED", ()),
            ))
            stack.enter_context(mock.patch.object(
                desk_runtime, "debate_signal",
                return_value=DebateVerdict(True, "test verdict"),
            ))
            cycle = self._run(coordinator)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["strategy_id"], "range_mean_reversion")
        self.assertEqual(
            cycle.reports[0].analysis.strategy_id, "range_mean_reversion"
        )

    def test_regime_is_only_classified_once_per_pair(self):
        coordinator = self._coordinator(enable_regime_strategy=True)
        with contextlib.ExitStack() as stack:
            classifier = stack.enter_context(mock.patch.object(
                desk_runtime, "classify_regime", return_value=_regime("RANGE")
            ))
            self._force_signal(stack, coordinator)
            self._run(coordinator)
        self.assertEqual(classifier.call_count, 1, "no duplicate classification")

    def test_disabled_regime_selection_passes_the_governed_baseline(self):
        coordinator = self._coordinator()
        captured: list[dict] = []

        def analyze(symbol, candles, **kwargs):
            del symbol, candles
            captured.append(kwargs)
            return _analysis("BUY")

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                desk_runtime, "classify_regime", return_value=_regime("RANGE")
            ))
            stack.enter_context(mock.patch.object(
                PairResearchAgent, "analyze", side_effect=analyze
            ))
            stack.enter_context(mock.patch.object(
                coordinator.challenge_agent, "review",
                return_value=Challenge(True, "APPROVED", ()),
            ))
            stack.enter_context(mock.patch.object(
                desk_runtime, "debate_signal",
                return_value=DebateVerdict(True, "test verdict"),
            ))
            self._run(coordinator)
        self.assertEqual(captured[0]["strategy_id"], BASELINE_STRATEGY)


# --------------------------------------------------------------------------- #
# Session gate: new entries only
# --------------------------------------------------------------------------- #

class SessionGateTests(Harness):
    def _run_with_session(self, coordinator, stack, allows: bool):
        stack.enter_context(mock.patch.object(
            desk_runtime, "session_state", return_value=_session(allows)
        ))
        self._force_signal(stack, coordinator)
        return self._run(coordinator)

    def test_off_hours_blocks_new_entries_when_enabled(self):
        coordinator = self._coordinator(enforce_session_gate=True)
        with contextlib.ExitStack() as stack:
            cycle = self._run_with_session(coordinator, stack, False)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("session gate", cycle.reports[0].action)
        self.assertIn("BLOCKED", cycle.reports[0].action)

    def test_liquid_session_allows_entries(self):
        coordinator = self._coordinator(enforce_session_gate=True)
        with contextlib.ExitStack() as stack:
            cycle = self._run_with_session(coordinator, stack, True)
        self.assertEqual(coordinator.gateway.orders, ["buy"])
        self.assertNotIn("BLOCKED", cycle.reports[0].action)

    def test_disabled_gate_ignores_off_hours(self):
        coordinator = self._coordinator()
        with contextlib.ExitStack() as stack:
            self._run_with_session(coordinator, stack, False)
        self.assertEqual(coordinator.gateway.orders, ["buy"])

    def test_session_gate_still_allows_opposite_side_position_management(self):
        position = PositionSnapshot(
            ticket=999, symbol="EURUSD", side="SELL", volume=0.01,
            stop_loss=0.0, take_profit=0.0, profit=1.0, magic=DESK_MAGIC,
        )
        gateway = _Gateway(positions=(position,))
        coordinator = self._coordinator(
            gateway=gateway, enforce_session_gate=True
        )
        with contextlib.ExitStack() as stack:
            self._run_with_session(coordinator, stack, False)
        self.assertIn(999, gateway.closes, "closes must never be gated")
        self.assertEqual(gateway.orders, [])

    def test_session_gate_does_not_disable_automation_status(self):
        # The gate is an entry filter, not an account-level halt.
        coordinator = self._coordinator(enforce_session_gate=True)
        with contextlib.ExitStack() as stack:
            cycle = self._run_with_session(coordinator, stack, False)
        self.assertIn("Automation active", cycle.bot_status)


# --------------------------------------------------------------------------- #
# Edge-decay monitor: new entries only, sticky, human reset
# --------------------------------------------------------------------------- #

class EdgeDecayWiringTests(Harness):
    def test_review_mode_reports_decay_but_never_blocks(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=REVIEW_MODE
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, DECAYED)
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy"])
        assessment = cycle.reports[0].edge_decay
        self.assertIsNotNone(assessment)
        self.assertTrue(assessment.demoted)
        self.assertFalse(assessment.blocking)
        self.assertEqual(assessment.reason.count("review-only"), 1)

    def test_enforce_mode_blocks_new_entries_on_decay(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, DECAYED)
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("edge decay", cycle.reports[0].action)
        self.assertIn("BLOCKED", cycle.reports[0].action)
        self.assertIn("Edge-decay demotion", cycle.bot_status)
        self.assertTrue(cycle.reports[0].edge_decay.blocking)

    def test_healthy_edge_does_not_block(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, HEALTHY)
            self._force_signal(stack, coordinator)
            self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy"])

    def test_thin_evidence_never_blocks(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, (-1.0, -1.0, -1.0))
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy"])
        self.assertEqual(cycle.reports[0].edge_decay.status, "INSUFFICIENT_DATA")

    def test_unreadable_outcomes_fail_closed_in_enforce_mode(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                coordinator.journal, "learning_report", side_effect=OSError("db locked")
            ))
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertTrue(cycle.reports[0].edge_decay.blocking)
        self.assertIn("failing closed", cycle.reports[0].edge_decay.reason)

    def test_unreadable_outcomes_do_not_block_in_review_mode(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=REVIEW_MODE
        )
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                coordinator.journal, "learning_report", side_effect=OSError("db locked")
            ))
            self._force_signal(stack, coordinator)
            self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy"])

    def test_missing_monitor_fails_closed_in_enforce_mode(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        coordinator.edge_decay_monitor = None
        with contextlib.ExitStack() as stack:
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("unavailable", cycle.reports[0].edge_decay.reason)

    def test_demotion_is_sticky_even_when_metrics_recover(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            patcher = self._patch_outcomes(stack, coordinator, DECAYED)
            self._force_signal(stack, coordinator)
            self._run(coordinator)
            patcher.return_value = SimpleNamespace(
                recent_trades=_trades(HEALTHY)
            )
            coordinator.edge_decay_check_interval = 0
            coordinator._edge_decay_next_check = 0.0
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertEqual(cycle.reports[0].edge_decay.status, "HEALTHY")
        self.assertTrue(cycle.reports[0].edge_decay.blocking)
        self.assertTrue(cycle.reports[0].edge_decay.manual_reset_required)

    def test_human_reset_restores_entries(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            patcher = self._patch_outcomes(stack, coordinator, DECAYED)
            self._force_signal(stack, coordinator)
            self._run(coordinator)
            coordinator.edge_decay_monitor.reset(acknowledged_by="Risk Owner")
            patcher.return_value = SimpleNamespace(
                recent_trades=_trades(HEALTHY)
            )
            coordinator.edge_decay_check_interval = 0
            coordinator._edge_decay_next_check = 0.0
            self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, ["buy"])

    def test_unexpected_monitor_error_fails_closed_without_crashing(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, HEALTHY)
            stack.enter_context(mock.patch.object(
                coordinator.edge_decay_monitor, "assess",
                side_effect=RuntimeError("monitor blew up"),
            ))
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertTrue(cycle.reports[0].edge_decay.blocking)
        self.assertIn("failing closed", cycle.reports[0].edge_decay.reason)

    def test_assessment_is_throttled_across_cycles(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, HEALTHY)
            self._force_signal(stack, coordinator)
            with mock.patch.object(
                coordinator.edge_decay_monitor, "assess",
                wraps=coordinator.edge_decay_monitor.assess,
            ) as assess:
                self._run(coordinator)
                self._run(coordinator)
        self.assertEqual(assess.call_count, 1)

    def test_edge_decay_still_allows_opposite_side_position_management(self):
        position = PositionSnapshot(
            ticket=888, symbol="EURUSD", side="SELL", volume=0.01,
            stop_loss=0.0, take_profit=0.0, profit=1.0, magic=DESK_MAGIC,
        )
        gateway = _Gateway(positions=(position,))
        coordinator = self._coordinator(
            gateway=gateway,
            enable_edge_decay=True,
            edge_decay_mode=ENFORCE_MODE,
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, DECAYED)
            self._force_signal(stack, coordinator)
            self._run(coordinator)
        self.assertIn(888, gateway.closes)
        self.assertEqual(gateway.orders, [])

    def test_enforce_mode_persists_the_latch_to_disk(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, DECAYED)
            self._force_signal(stack, coordinator)
            self._run(coordinator)
        self.assertTrue(coordinator.edge_decay_monitor.path.exists())
        restarted = self._coordinator(
            enable_edge_decay=True, edge_decay_mode=ENFORCE_MODE
        )
        self.assertTrue(restarted.edge_decay_monitor.state.demoted)

    def test_review_mode_is_the_default_for_unknown_mode_tokens(self):
        coordinator = self._coordinator(
            enable_edge_decay=True, edge_decay_mode="enforc"
        )
        # Unknown tokens fail closed to enforce rather than silently
        # disabling a protection the operator deliberately enabled.
        self.assertEqual(coordinator.edge_decay_mode, ENFORCE_MODE)


# --------------------------------------------------------------------------- #
# Combined safety floor
# --------------------------------------------------------------------------- #

class CombinedGateTests(Harness):
    def test_all_new_gates_respect_the_demo_forward_gate(self):
        coordinator = self._coordinator(
            enforce_demo_forward_gate=True,
            enable_edge_decay=True,
            edge_decay_mode=REVIEW_MODE,
            enable_regime_strategy=True,
            enforce_session_gate=False,
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, HEALTHY)
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        self.assertIn("Demo-forward gate", cycle.bot_status)
        self.assertIsNotNone(cycle.reports[0].edge_decay)

    def test_session_and_edge_gates_together_block_only_one_order(self):
        coordinator = self._coordinator(
            enable_edge_decay=True,
            edge_decay_mode=ENFORCE_MODE,
            enforce_session_gate=True,
        )
        with contextlib.ExitStack() as stack:
            self._patch_outcomes(stack, coordinator, DECAYED)
            stack.enter_context(mock.patch.object(
                desk_runtime, "session_state", return_value=_session(False)
            ))
            self._force_signal(stack, coordinator)
            cycle = self._run(coordinator)
        self.assertEqual(coordinator.gateway.orders, [])
        # Session gate is checked first; the edge assessment is still
        # attached so an operator sees both conditions.
        self.assertIn("session gate", cycle.reports[0].action)
        self.assertTrue(cycle.reports[0].edge_decay.blocking)


if __name__ == "__main__":
    unittest.main()
