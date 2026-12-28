"""Offline tests for the four pure-Python desk agentic-capability modules.

These tests exercise real behaviour of desk_evidence, desk_market_state,
desk_exit_manager and desk_supervision.  They are pure-Python: no MT5, no
network, no Tkinter and no wall-clock sleeps (the Supervisor is injected with
a no-op sleep function).

Note: the modules live at the project root, which is on sys.path when the
suite is run as ``python -m unittest tests.test_agentic_capabilities``.
"""
from __future__ import annotations

import json
import logging
import math
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import desk_evidence
import desk_exit_manager
import desk_market_state
import desk_supervision

# --------------------------------------------------------------------------- #
# Shared fixtures / helpers
# --------------------------------------------------------------------------- #

# 60 realized R-multiples: 40 wins of +2R and 20 losses of -1R -> net +60R,
# mean +1.0R.  A strongly positive, statistically significant series.
POSITIVE = [2.0, -1.0] * 20 + [2.0] * 20
# Mirror image: 40 losses of -2R and 20 wins of +1R -> net -60R, mean -1.0R.
NEGATIVE = [-2.0, 1.0] * 20 + [-2.0] * 20

# A fixed, JSON-serialisable strategy config used by the gate tests.  The
# DemoForwardGate adopts/freeze-checks a digest of this mapping, so the SAME
# object must be supplied on every evaluate() call unless a freeze violation
# is the behaviour under test.
CONFIG = {"symbol": "EURUSD", "lot": 0.1}


def _rising_bars(n: int = 60):
    closes = [100.0 + i for i in range(n)]
    highs = [c + 0.5 for c in closes]
    lows = [c - 0.5 for c in closes]
    return closes, highs, lows


def _flat_bars(n: int = 60):
    return [100.0] * n, [100.5] * n, [99.5] * n


def _position(**overrides):
    base = dict(
        ticket=7, symbol="EURUSD", side="BUY", volume=1.0,
        entry_price=1.0, current_price=1.0, stop_loss=None,
        take_profit=None, opened_at=0, profit=0.0,
    )
    base.update(overrides)
    return desk_exit_manager.PositionView(**base)


def _context(**overrides):
    base = dict(now=100, initial_stop_distance=0.01, atr=None)
    base.update(overrides)
    return desk_exit_manager.ExitContext(**base)


def _reset_forex_logger():
    """Remove and CLOSE the handlers installed by configure_logging.

    Closing the RotatingFileHandler releases desk.jsonl, which is required on
    Windows before a TemporaryDirectory can be removed.
    """
    logger = logging.getLogger("forex_desk")
    for handler in list(logger.handlers):
        if getattr(handler, "_forex_desk", False):
            logger.removeHandler(handler)
            handler.close()


class _RecordingReporter:
    """Test double for CrashReporter (avoids any network side effects)."""

    def __init__(self):
        self.calls = []

    def report(self, **kwargs):
        self.calls.append(kwargs)
        return False


def _evidence(series, **overrides):
    """analyze_evidence with small, fast (but still seeded) sample counts."""
    params = dict(bootstrap_samples=400, monte_carlo_samples=400)
    params.update(overrides)
    return desk_evidence.analyze_evidence(series, **params)


# --------------------------------------------------------------------------- #
# desk_evidence
# --------------------------------------------------------------------------- #

class EvidenceTests(unittest.TestCase):
    def test_empty_outcomes_inconclusive_with_reason(self):
        report = _evidence([])
        # Real API returns the verdict string "insufficient" (not the literal
        # word "inconclusive") for an empty series -- see the API-surprises note.
        self.assertEqual(report.verdict, "insufficient")
        self.assertNotIn(report.verdict, ("supported", "reject"))
        self.assertEqual(report.trades, 0)
        self.assertEqual(report.net_r, 0.0)
        self.assertEqual(report.expectancy_r, 0.0)
        self.assertIsNone(report.sharpe)
        self.assertIsNone(report.sortino)
        self.assertIsNone(report.deflated_sharpe)
        self.assertIsNone(report.bootstrap_ci_low)
        self.assertIsNone(report.bootstrap_ci_high)
        self.assertIsNone(report.monte_carlo_ruin_probability)
        self.assertGreater(len(report.reasons), 0)
        self.assertTrue(any("No finite trade outcomes" in r for r in report.reasons))

    def test_positive_series_expectancy_ratios_and_verdict(self):
        report = _evidence(POSITIVE)
        self.assertEqual(report.trades, 60)
        self.assertGreater(report.net_r, 0.0)
        self.assertGreater(report.expectancy_r, 0.0)
        self.assertGreater(report.win_rate, 50.0)
        self.assertGreater(report.profit_factor, 1.0)
        # Sharpe / Sortino must be computed AND finite for a dispersed series.
        self.assertIsNotNone(report.sharpe)
        self.assertTrue(math.isfinite(report.sharpe))
        self.assertIsNotNone(report.sortino)
        self.assertTrue(math.isfinite(report.sortino))
        self.assertIsNotNone(report.p_value)
        self.assertTrue(0.0 <= report.p_value <= 1.0)
        self.assertEqual(report.verdict, "supported")

    def test_negative_series_rejected(self):
        report = _evidence(NEGATIVE)
        self.assertLess(report.net_r, 0.0)
        self.assertLess(report.expectancy_r, 0.0)
        self.assertLess(report.profit_factor, 1.0)
        self.assertEqual(report.verdict, "reject")
        self.assertTrue(any("expectancy" in r for r in report.reasons))

    def test_bootstrap_ci_low_le_high(self):
        for series in (POSITIVE, NEGATIVE):
            with self.subTest(series=series[:4]):
                report = _evidence(series)
                self.assertIsNotNone(report.bootstrap_ci_low)
                self.assertIsNotNone(report.bootstrap_ci_high)
                self.assertLessEqual(report.bootstrap_ci_low, report.bootstrap_ci_high)
        self.assertTrue(
            0.0 <= _evidence(POSITIVE).monte_carlo_ruin_probability <= 1.0
        )

    def test_more_trials_worsens_deflated_sharpe_and_verdict(self):
        low = _evidence(POSITIVE, trials=1)
        high = _evidence(POSITIVE, trials=10 ** 9)
        self.assertIsNotNone(low.deflated_sharpe)
        self.assertIsNotNone(high.deflated_sharpe)
        # The multiple-testing penalty is strictly positive -> deflated Sharpe
        # can only drop (worsen) as trials increase.
        self.assertLess(high.deflated_sharpe, low.deflated_sharpe)
        rank = {"insufficient": 0, "reject": 1, "inconclusive": 2, "supported": 3}
        self.assertLessEqual(rank[high.verdict], rank[low.verdict])
        self.assertEqual(low.verdict, "supported")
        self.assertNotEqual(high.verdict, "supported")

    def test_optional_stats_and_input_sanitization(self):
        # bootstrap/mc disabled -> optional stats become None, core stats stay.
        zero = _evidence(POSITIVE, bootstrap_samples=0, monte_carlo_samples=0)
        self.assertIsNone(zero.bootstrap_ci_low)
        self.assertIsNone(zero.bootstrap_ci_high)
        self.assertIsNone(zero.monte_carlo_ruin_probability)
        self.assertIsNotNone(zero.sharpe)
        # Non-finite and non-numeric outcomes are dropped before any stats.
        dirty = _evidence(
            [1.0, float("nan"), float("inf"), -float("inf"),
             "abc", None, 2.0, -1.0]
        )
        self.assertEqual(dirty.trades, 3)
        self.assertAlmostEqual(dirty.net_r, 2.0)

    def test_same_seed_is_deterministic(self):
        a = _evidence(POSITIVE)
        b = _evidence(POSITIVE)
        self.assertEqual(a, b)  # frozen dataclass equality
        # A different seed must not change the deterministic (non-random) core.
        c = _evidence(POSITIVE, seed=999)
        self.assertEqual(a.net_r, c.net_r)
        self.assertEqual(a.expectancy_r, c.expectancy_r)
        self.assertEqual(a.sharpe, c.sharpe)
        self.assertEqual(a.sortino, c.sortino)

    def test_format_evidence_report_contains_verdict_and_numbers(self):
        report = _evidence(POSITIVE)
        text = desk_evidence.format_evidence_report(report)
        self.assertIn("verdict:", text)
        self.assertIn(report.verdict, text)
        self.assertIn("trades:", text)
        self.assertIn("net_R:", text)
        self.assertIn("expectancy_R:", text)
        self.assertIn("profit_factor:", text)
        self.assertIn("sharpe:", text)
        self.assertIn(f"{report.expectancy_r:.4f}", text)
        self.assertIn(f"{report.net_r:.2f}", text)
        self.assertIn("Past performance", text)
        # Empty report renders n/a for the optional numbers and its verdict.
        empty = _evidence([])
        empty_text = desk_evidence.format_evidence_report(empty)
        self.assertIn(empty.verdict, empty_text)
        self.assertIn("n/a", empty_text)


# --------------------------------------------------------------------------- #
# desk_evidence.DemoForwardGate
# --------------------------------------------------------------------------- #

class DemoForwardGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _path(self, name):
        return Path(self._tmp.name) / name

    def _gate(self, path=None, **kwargs):
        return desk_evidence.DemoForwardGate(path or self._path("gate.json"), **kwargs)

    def _evaluate(self, gate, **overrides):
        args = dict(
            account_is_demo=True, equity=1000.0, starting_equity=1000.0,
            closed_trades=0, config=CONFIG, unexplained_blocks=0,
            kill_switch_trips=0, gate_violations=0,
            account_login=123,
        )
        args.update(overrides)
        return gate.evaluate(**args)

    @staticmethod
    def _has(blocked_reasons, fragment):
        return any(fragment in reason for reason in blocked_reasons)

    def test_new_gate_blocks_entries_during_review(self):
        gate = self._gate()
        decision = self._evaluate(gate)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.phase, "review-only")
        self.assertTrue(self._has(decision.blocked_reasons, "review sessions"))
        self.assertEqual(gate.state().get("review_sessions"), 0)

    def test_review_sessions_required_before_demo_auto(self):
        gate = self._gate()
        start = 1_767_225_600
        for day in range(4):
            gate.note_review_session(account_login=123, now=start + day * 86400)
        self.assertFalse(self._evaluate(gate).allowed)
        self.assertEqual(self._evaluate(gate).phase, "review-only")
        gate.note_review_session(account_login=123, now=start + 4 * 86400)
        decision = self._evaluate(gate)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.phase, "demo-auto")
        # Counters are persisted and independently tracked.
        self.assertEqual(gate.state()["review_sessions"], 5)
        self.assertEqual(gate.state()["trades_recorded"], 0)
        gate.note_trade()
        self.assertEqual(gate.state()["trades_recorded"], 1)

    def test_review_sessions_are_account_bound_and_once_per_utc_day(self):
        gate = self._gate()
        now = 1_767_225_600
        gate.note_review_session(account_login=123, now=now)
        with self.assertRaisesRegex(ValueError, "already been recorded"):
            gate.note_review_session(account_login=123, now=now + 3600)
        with self.assertRaisesRegex(ValueError, "another account"):
            gate.note_review_session(account_login=456, now=now + 86400)

    def test_failed_review_state_write_does_not_count_the_session(self):
        gate = self._gate()
        with mock.patch.object(gate, "_write_state", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                gate.note_review_session(account_login=123)
        self.assertEqual(gate.state(), {})

    def test_trades_during_review_phase_are_flagged(self):
        gate = self._gate()
        gate.note_trade()  # trade recorded while still in review-only phase
        decision = self._evaluate(gate)
        self.assertFalse(decision.allowed)
        self.assertTrue(
            self._has(decision.blocked_reasons, "review-only phase")
        )

    def test_trade_cap_at_max_trades(self):
        gate = self._gate()
        start = 1_767_225_600
        for day in range(5):
            gate.note_review_session(account_login=123, now=start + day * 86400)
        self.assertTrue(self._evaluate(gate).allowed)  # unlocked demo-auto
        at_cap = self._evaluate(gate, closed_trades=30)
        self.assertFalse(at_cap.allowed)
        self.assertEqual(at_cap.phase, "halted")
        self.assertTrue(self._has(at_cap.blocked_reasons, "trade cap"))
        # Just below the cap is still permitted.
        self.assertTrue(self._evaluate(gate, closed_trades=29).allowed)

    def test_hard_halts_block_entries(self):
        with self.subTest("drawdown breach"):
            gate = self._gate(self._path("g_dd.json"))
            decision = self._evaluate(gate, equity=960.0, starting_equity=1000.0)
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.phase, "halted")
            self.assertTrue(self._has(decision.blocked_reasons, "drawdown"))
            # A 1% drawdown is below the 3% limit and does not halt.
            gate2 = self._gate(self._path("g_dd_ok.json"))
            start = 1_767_225_600
            for day in range(5):
                gate2.note_review_session(account_login=123, now=start + day * 86400)
            self.assertTrue(
                self._evaluate(gate2, equity=990.0, starting_equity=1000.0).allowed
            )
        with self.subTest("live account"):
            gate = self._gate(self._path("g_live.json"))
            decision = self._evaluate(gate, account_is_demo=False)
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.phase, "halted")
            self.assertTrue(self._has(decision.blocked_reasons, "live account"))
        with self.subTest("config freeze violation"):
            gate = self._gate(self._path("g_cfg.json"), frozen_config=CONFIG)
            self.assertFalse(self._evaluate(gate).allowed)  # review-only, not halted
            changed = self._evaluate(gate, config={"symbol": "GBPUSD", "lot": 0.1})
            self.assertFalse(changed.allowed)
            self.assertEqual(changed.phase, "halted")
            self.assertTrue(
                self._has(changed.blocked_reasons, "config freeze violation")
            )

    def test_reset_restores_initial_state(self):
        gate = self._gate()
        start = 1_767_225_600
        for day in range(5):
            gate.note_review_session(account_login=123, now=start + day * 86400)
        for _ in range(3):
            gate.note_trade()
        self.assertEqual(gate.state()["review_sessions"], 5)
        self.assertTrue(self._evaluate(gate).allowed)  # demo-auto before reset
        gate.reset(config=CONFIG)
        state = gate.state()
        self.assertEqual(state["review_sessions"], 0)
        self.assertEqual(state["trades_recorded"], 0)
        decision = self._evaluate(gate)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.phase, "review-only")


# --------------------------------------------------------------------------- #
# desk_market_state
# --------------------------------------------------------------------------- #

class MarketStateTests(unittest.TestCase):
    def test_classify_regime(self):
        closes, highs, lows = _rising_bars()
        up = desk_market_state.classify_regime(closes, highs, lows)
        self.assertEqual(up.regime, "TREND_UP")
        self.assertEqual(up.bias, "UP")
        self.assertIsInstance(up.trend_strength, float)
        self.assertTrue(up.reason)  # non-empty reason

        fc, fh, fl = _flat_bars()
        flat = desk_market_state.classify_regime(fc, fh, fl)
        self.assertEqual(flat.regime, "RANGE")
        self.assertEqual(flat.bias, "FLAT")

        for label, (c, h, lo) in {
            "too short": ([1, 2, 3], [1, 2, 3], [1, 2, 3]),
            "empty": ([], [], []),
        }.items():
            with self.subTest(case=label):
                snap = desk_market_state.classify_regime(c, h, lo)
                self.assertIsInstance(snap, desk_market_state.RegimeSnapshot)
                self.assertEqual(snap.regime, "UNKNOWN")
                self.assertTrue(snap.reason)

    def test_regime_strategy_map(self):
        for regime in ("TREND_UP", "TREND_DOWN", "RANGE",
                       "HIGH_VOLATILITY", "UNKNOWN", "nonsense"):
            with self.subTest(regime=regime):
                result = desk_market_state.regime_strategy_map(regime)
                self.assertIsInstance(result, tuple)
                self.assertGreater(len(result), 0)
                self.assertTrue(all(isinstance(s, str) and s for s in result))
        self.assertIn("trend_pullback", desk_market_state.regime_strategy_map("TREND_UP"))
        self.assertIn("range_mean_reversion", desk_market_state.regime_strategy_map("RANGE"))
        self.assertEqual(
            desk_market_state.regime_strategy_map("nonsense"),
            ("mtf_sma_baseline",),
        )
        # Lookup is case-insensitive.
        self.assertEqual(
            desk_market_state.regime_strategy_map("range"),
            desk_market_state.regime_strategy_map("RANGE"),
        )

    def test_session_state(self):
        cases = [
            (14, 0, False, True, "OVERLAP"),     # London/NY overlap
            (8, 0, False, True, "LONDON"),       # London
            (12, 0, False, True, "NEW_YORK"),    # New York
            (20, 0, False, False, "OFF_HOURS"),  # off-hours blocked
            (20, 0, True, True, "OFF_HOURS"),    # off-hours explicitly allowed
            (8, 5, False, False, "LONDON"),      # Saturday -> weekend block
            (8, 6, True, False, "LONDON"),       # allow_off_hours cannot bypass weekend
            (21, 4, False, False, "OFF_HOURS"),  # Friday late -> weekend-gap block
        ]
        for hour, weekday, allow, expected_allowed, expected_session in cases:
            with self.subTest(hour=hour, weekday=weekday, allow=allow):
                info = desk_market_state.session_state(
                    hour, utc_weekday=weekday, allow_off_hours=allow
                )
                self.assertEqual(info.session, expected_session)
                self.assertEqual(info.allows_new_entries, expected_allowed)
                self.assertTrue(info.reason)
        self.assertTrue(desk_market_state.session_state(14).is_liquid)

    def test_currency_exposure_same_direction_usd_breach(self):
        exposure = desk_market_state.currency_exposure(
            [("EURUSD", "BUY", 2.0), ("GBPUSD", "BUY", 2.0)],
            max_bucket_lots=1.0,
        )
        self.assertEqual(exposure.net_currency_exposure["USD"], -4.0)
        self.assertEqual(exposure.largest_bucket, "USD")
        self.assertEqual(exposure.largest_bucket_value, -4.0)
        self.assertFalse(exposure.within_limit)  # flagged
        self.assertIn("EURUSD", exposure.correlated_pairs)
        self.assertIn("GBPUSD", exposure.correlated_pairs)
        self.assertIn("breached", exposure.reason)

    def test_currency_exposure_nets_signed_exposure(self):
        # Opposite sides of the same pair NET rather than sum absolute lots:
        # +2 BUY and -1 SELL of EURUSD leaves +1 EUR / -1 USD (not 3 lots).
        same_pair = desk_market_state.currency_exposure(
            [("EURUSD", "BUY", 2.0), ("EURUSD", "SELL", 1.0)]
        )
        self.assertAlmostEqual(same_pair.net_currency_exposure["EUR"], 1.0)
        self.assertAlmostEqual(same_pair.net_currency_exposure["USD"], -1.0)

        # USD is the quote of EURUSD but the base of USDJPY, so two BUY legs
        # produce opposite-signed USD contributions that CANCEL to zero.
        netted = desk_market_state.currency_exposure(
            [("EURUSD", "BUY", 1.0), ("USDJPY", "BUY", 1.0)]
        )
        self.assertAlmostEqual(netted.net_currency_exposure.get("USD", 0.0), 0.0)
        self.assertTrue(netted.within_limit)

        # Document the real sign convention (API surprise): EURUSD long + USDJPY
        # short are BOTH short-USD legs, so they ADD to -2 rather than cancel.
        literal = desk_market_state.currency_exposure(
            [("EURUSD", "BUY", 1.0), ("USDJPY", "SELL", 1.0)]
        )
        self.assertAlmostEqual(literal.net_currency_exposure["USD"], -2.0)

        # A malformed (non-6-char) symbol is skipped, yielding no exposure.
        skipped = desk_market_state.currency_exposure([("BAD", "BUY", 1.0)])
        self.assertEqual(skipped.net_currency_exposure, {})
        self.assertIsNone(skipped.largest_bucket)
        self.assertTrue(skipped.within_limit)

    def test_build_thesis(self):
        closes, highs, lows = _rising_bars()
        regime = desk_market_state.classify_regime(closes, highs, lows)
        thesis = desk_market_state.build_thesis(
            symbol="EURUSD", direction="long", regime=regime,
            stop_distance=0.005, reward_risk=2.0, confluence=0.7,
            spread=0.0001, now=111,
        )
        self.assertEqual(thesis.symbol, "EURUSD")
        self.assertEqual(thesis.direction, "LONG")  # direction is upper-cased
        self.assertEqual(thesis.regime, "TREND_UP")
        self.assertEqual(thesis.created_at, 111)  # explicit now, no wall clock
        self.assertEqual(thesis.stop_distance, 0.005)
        self.assertEqual(thesis.reward_risk, 2.0)
        self.assertTrue(thesis.thesis.strip())
        self.assertGreater(len(thesis.invalidation), 0)
        self.assertTrue(all(isinstance(c, str) and c.strip() for c in thesis.invalidation))
        self.assertTrue(any("stop distance" in c for c in thesis.invalidation))
        self.assertTrue(any("Spread exceeds" in c for c in thesis.invalidation))
        self.assertFalse(any("high-impact" in c.lower() for c in thesis.invalidation))

        enriched = desk_market_state.build_thesis(
            symbol="EURUSD", direction="LONG", regime=regime,
            stop_distance=0.005, reward_risk=2.0, confluence=0.7,
            spread=0.0001, high_impact_event=True,
            matched_news=("NFP", "FOMC"), now=222,
        )
        self.assertGreater(len(enriched.invalidation), len(thesis.invalidation))
        self.assertTrue(any("high-impact" in c.lower() for c in enriched.invalidation))
        self.assertTrue(any("NFP" in c for c in enriched.invalidation))
        self.assertTrue(any("FOMC" in c for c in enriched.invalidation))


# --------------------------------------------------------------------------- #
# desk_exit_manager
# --------------------------------------------------------------------------- #

class ExitTests(unittest.TestCase):
    def test_partial_profit_yields_close_partial(self):
        # R = (1.02 - 1.00) / 0.01 = 2.0, well past partial_at_r (1.0).
        action = desk_exit_manager.decide_exit(
            _position(current_price=1.02), _context()
        )
        self.assertEqual(action.kind, "CLOSE_PARTIAL")
        self.assertIsNotNone(action.volume)
        self.assertGreater(action.volume, 0.0)
        self.assertLessEqual(action.volume, _position().volume)
        self.assertEqual(action.priority, 60)
        self.assertIn("partial", action.reason.lower())

    def test_max_hold_time_yields_time_based_close(self):
        action = desk_exit_manager.decide_exit(
            _position(current_price=1.02), _context(now=300000)
        )
        self.assertEqual(action.kind, "CLOSE_FULL")
        self.assertEqual(action.priority, 80)
        self.assertIn("max hold", action.reason.lower())

    def test_losing_position_with_no_trigger_holds(self):
        # R = (0.995 - 1.00) / 0.01 = -0.5 -> no exit condition.
        action = desk_exit_manager.decide_exit(
            _position(current_price=0.995), _context()
        )
        self.assertEqual(action.kind, "NONE")
        self.assertEqual(action.priority, 0)
        self.assertIsNone(action.volume)
        self.assertIsNone(action.new_stop)

    def test_breakeven_threshold_yields_move_stop(self):
        # Custom policy keeps partial/trail out of the way so the breakeven
        # branch (MOVE_STOP, real action name) is exercised at R = 1.2.
        policy = desk_exit_manager.ExitPolicy(
            partial_at_r=5.0, trail_after_r=99.0, breakeven_at_r=1.0
        )
        action = desk_exit_manager.decide_exit(
            _position(current_price=1.012), _context(), policy
        )
        self.assertEqual(action.kind, "MOVE_STOP")
        self.assertAlmostEqual(action.new_stop, 1.0)
        self.assertEqual(action.priority, 40)
        self.assertIn("breakeven", action.reason.lower())

    def test_hard_close_full_triggers(self):
        cases = [
            ("thesis invalidated", dict(thesis_invalidated=True,
                                        semis_invalidation_reason="regime flip"), 100),
            ("high impact event", dict(high_impact_event=True), 90),
            ("spread doubled", dict(spread=0.0004, entry_spread=0.0001), 85),
        ]
        for label, ctx_overrides, expected_priority in cases:
            with self.subTest(case=label):
                action = desk_exit_manager.decide_exit(
                    _position(current_price=1.01), _context(**ctx_overrides)
                )
                self.assertEqual(action.kind, "CLOSE_FULL")
                self.assertEqual(action.priority, expected_priority)
        # The custom invalidation reason is surfaced.
        action = desk_exit_manager.decide_exit(
            _position(), _context(thesis_invalidated=True,
                                  semis_invalidation_reason="regime flip")
        )
        self.assertIn("regime flip", action.reason)

    def test_prioritize_orders_and_drops_none(self):
        mk = desk_exit_manager.ExitAction
        full = mk(1, "EURUSD", "CLOSE_FULL", None, None, None, "full", 100)
        full2 = mk(2, "GBPUSD", "CLOSE_FULL", None, None, None, "full2", 100)
        partial = mk(3, "EURUSD", "CLOSE_PARTIAL", 0.5, None, None, "partial", 60)
        modify = mk(4, "EURUSD", "MOVE_STOP", None, 1.0, None, "modify", 40)
        none = mk(5, "EURUSD", "NONE", None, None, None, "none", 0)
        result = desk_exit_manager.prioritize([modify, none, partial, full2, full])
        self.assertIsInstance(result, tuple)
        # CLOSE_FULL > CLOSE_PARTIAL > MOVE_STOP; NONE dropped; ties by ticket.
        self.assertEqual(result, (full, full2, partial, modify))
        self.assertNotIn(none, result)
        self.assertEqual(desk_exit_manager.prioritize([none]), ())


# --------------------------------------------------------------------------- #
# desk_supervision
# --------------------------------------------------------------------------- #

class SupervisionTests(unittest.TestCase):
    def setUp(self):
        _reset_forex_logger()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup)
        self.log_dir = Path(self._tmp.name)
        self.logger = desk_supervision.configure_logging(self.log_dir)
        # Drop the console StreamHandler so logging does not pollute stderr;
        # keep the RotatingFileHandler (marked _forex_desk) which writes jsonl.
        for handler in list(self.logger.handlers):
            if type(handler) is logging.StreamHandler:
                self.logger.removeHandler(handler)

    def _cleanup(self):
        _reset_forex_logger()  # close desk.jsonl BEFORE the temp dir is removed
        self._tmp.cleanup()

    def _jsonl(self):
        text = (self.log_dir / "desk.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.strip().splitlines() if line.strip()]

    def test_configure_logging_writes_jsonl(self):
        self.logger.info("hello from test", extra={"event": "unit_test",
                                                    "context": {"n": 42}})
        hb = desk_supervision.Heartbeat(self.log_dir / "hb.json")
        hb.beat(status="ok", detail="beat")
        records = self._jsonl()
        self.assertGreaterEqual(len(records), 2)
        self.assertTrue(any(r.get("message") == "hello from test" for r in records))
        self.assertTrue(any(r.get("event") == "unit_test"
                            and r.get("context") == {"n": 42} for r in records))
        self.assertTrue(any(r.get("event") == "heartbeat" for r in records))
        self.assertTrue(all("ts" in r and "level" in r and "logger" in r
                            for r in records))

    def test_heartbeat_last_is_stale_and_thresholds(self):
        hb = desk_supervision.Heartbeat(self.log_dir / "hb.json")
        self.assertIsNone(hb.last())
        self.assertTrue(hb.is_stale())  # no record -> stale
        r1 = hb.beat()
        self.assertEqual(r1.cycle, 1)
        self.assertIsInstance(r1.timestamp, float)
        self.assertGreater(r1.timestamp, 0.0)
        self.assertEqual(hb.last(), r1)
        r2 = hb.beat(status="warn", detail="degraded")
        self.assertEqual(r2.cycle, 2)
        self.assertEqual(hb.last().status, "warn")
        self.assertFalse(hb.is_stale(now=r1.timestamp + 1.0))    # 1s < 300s
        self.assertTrue(hb.is_stale(now=r1.timestamp + 301.0))   # 301s >= 300s
        # A zero/negative stale threshold is stale even at the exact beat time.
        for threshold in (0.0, -1.0):
            with self.subTest(threshold=threshold):
                h = desk_supervision.Heartbeat(
                    self.log_dir / f"hb_{threshold}.json",
                    stale_after_seconds=threshold,
                )
                rec = h.beat()
                self.assertTrue(h.is_stale(now=rec.timestamp))
        hb.close()  # no exception

    def test_crash_reporter_writes_record(self):
        reporter = desk_supervision.CrashReporter()  # no token -> log-only, False
        self.assertFalse(
            reporter.report(title="UnitCrash", error="boom", context={"k": 1})
        )
        self.assertFalse(
            reporter.report(title="UnitCrashExc", error=ValueError("bad"))
        )
        crash = [r for r in self._jsonl() if r.get("event") == "crash_report"]
        self.assertGreaterEqual(len(crash), 2)
        self.assertTrue(any("UnitCrash" in r.get("message", "") for r in crash))
        self.assertTrue(any("ValueError" in r.get("message", "") for r in crash))

    def test_supervisor_clean_run_calls_cycle_once(self):
        hb = desk_supervision.Heartbeat(self.log_dir / "hb.json")
        reporter = _RecordingReporter()
        stop = threading.Event()
        calls = []

        def cycle():
            calls.append(1)
            stop.set()  # set from inside the cycle to avoid any hanging

        sup = desk_supervision.Supervisor(
            desk_supervision.SupervisorConfig(poll_seconds=0.0),
            hb, reporter, sleep=lambda seconds: None,
        )
        self.assertEqual(sup.run(cycle, stop), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(reporter.calls), 0)
        self.assertTrue(stop.is_set())

    def test_supervisor_exits_after_max_consecutive_errors(self):
        hb = desk_supervision.Heartbeat(self.log_dir / "hb.json")
        reporter = _RecordingReporter()
        stop = threading.Event()
        calls = []

        def cycle():
            calls.append(1)
            raise RuntimeError("boom")

        sup = desk_supervision.Supervisor(
            desk_supervision.SupervisorConfig(
                max_consecutive_errors=3, poll_seconds=0.0,
                restart_backoff_seconds=0.0,
            ),
            hb, reporter, sleep=lambda seconds: None,
        )
        self.assertEqual(sup.run(cycle, stop), 1)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(reporter.calls), 3)
        self.assertTrue(stop.is_set())
        self.assertEqual(reporter.calls[-1]["context"]["consecutive_errors"], 3)

    def test_supervisor_recovers_from_transient_errors(self):
        hb = desk_supervision.Heartbeat(self.log_dir / "hb.json")
        reporter = _RecordingReporter()
        stop = threading.Event()
        calls = []

        def cycle():
            calls.append(1)
            if len(calls) <= 2:
                raise RuntimeError("transient")
            stop.set()

        sup = desk_supervision.Supervisor(
            desk_supervision.SupervisorConfig(
                max_consecutive_errors=5, poll_seconds=0.0,
                restart_backoff_seconds=0.0,
            ),
            hb, reporter, sleep=lambda seconds: None,
        )
        self.assertEqual(sup.run(cycle, stop), 0)  # keeps running -> clean exit
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(reporter.calls), 2)  # two recorded failures
        self.assertTrue(stop.is_set())


if __name__ == "__main__":
    unittest.main()
