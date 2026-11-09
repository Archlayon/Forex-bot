"""Offline tests for the executable per-symbol research detectors.

All price series in this file are SYNTHETIC test fixtures constructed to
exercise detector logic. They are not market data and are never presented as
historical prices or backtest results.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from desk_agents import PairResearchAgent
from desk_hypothesis_engine import (
    DETECTORS,
    HYPOTHESIS_BY_ID,
    SIGNAL_BUY,
    SIGNAL_SELL,
    SIGNAL_WAIT,
    HypothesisContext,
    HypothesisEvent,
    HypothesisSignal,
    atr_from_bars,
    detector_for,
    evaluate_hypothesis,
    evaluate_symbol,
    format_detector_registry,
    registry_completeness,
)
from desk_hypothesis_replay import (
    REPLAY_DISCLAIMER,
    ReplayBarData,
    format_replay,
    load_ohlc_csv,
    replay_symbol,
)
from desk_strategy import STRATEGY_CANDIDATES
from desk_strategy_playbook import (
    KIND_RISK_FILTER,
    PLAYBOOK_SYMBOLS,
    STATUS_RESEARCH_ONLY,
    all_playbooks,
)

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "run_strategy_playbook.py"
UTC = timezone.utc


def _bar(ts: int, o: float, h: float, lo: float, c: float) -> SimpleNamespace:
    return SimpleNamespace(timestamp=int(ts), open=o, high=h, low=lo, close=c)


def _epoch(day: date, minute: int) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) + minute * 60


def _flat_day(day: date, *, base: float = 1.1000, count: int = 288) -> tuple:
    """A full UTC day of M5 bars, flat around ``base``."""
    bars = []
    for i in range(count):
        minute = i * 5
        bars.append(_bar(_epoch(day, minute), base, base + 0.0010,
                         base - 0.0010, base + 0.0002))
    return tuple(bars)


def _context(
    symbol: str,
    bars: tuple,
    when: datetime,
    **overrides: object,
) -> HypothesisContext:
    values = {
        "symbol": symbol,
        "bars": bars,
        "utc_now": when,
        "spread": 0.0001,
        "atr": 0.001,
    }
    values.update(overrides)
    return HypothesisContext(**values)  # type: ignore[arg-type]


WED = date(2024, 1, 3)   # Wednesday
FRI5 = date(2024, 1, 5)  # day-of-month 5 -> Gotobi


class RegistryTests(unittest.TestCase):
    def test_every_catalog_hypothesis_has_an_executable_detector(self):
        missing, orphan = registry_completeness()
        self.assertEqual(missing, ())
        self.assertEqual(orphan, ())
        self.assertEqual(len(DETECTORS), len(HYPOTHESIS_BY_ID))
        self.assertEqual(len(DETECTORS), 22)

    def test_all_four_symbols_have_detectors(self):
        for symbol in PLAYBOOK_SYMBOLS:
            ids = [
                item.hypothesis_id for item in all_playbooks()[symbol].hypotheses
            ]
            self.assertTrue(ids)
            for item_id in ids:
                self.assertIn(item_id, DETECTORS)

    def test_no_detector_id_is_a_runtime_strategy(self):
        ids = set(DETECTORS)
        self.assertEqual(ids.intersection(STRATEGY_CANDIDATES), set())

    def test_detector_kinds_are_all_implemented(self):
        from desk_hypothesis_engine import _HANDLERS

        kinds = {spec.kind for spec in DETECTORS.values()}
        self.assertEqual(kinds, set(_HANDLERS))
        self.assertGreaterEqual(len(kinds), 14)

    def test_registry_text_states_the_safety_boundary(self):
        text = format_detector_registry()
        self.assertIn("NOT LIVE-READY", text)
        self.assertIn("Missing detectors: 0", text)
        self.assertIn("STRATEGY_CANDIDATES", text)

    def test_unknown_detector_raises_instead_of_returning_a_signal(self):
        with self.assertRaises(KeyError):
            detector_for("not_a_real_hypothesis")


class SignalInvariantTests(unittest.TestCase):
    def test_signals_are_forced_advisory_and_unvalidated(self):
        signal = HypothesisSignal(
            hypothesis_id="x", symbol="EURUSD", signal=SIGNAL_WAIT,
            reason="test", kind="STRATEGY",
            advisory_only=False, validation_stage="LIVE_READY",
        )
        self.assertTrue(signal.advisory_only)
        self.assertEqual(signal.validation_stage, STATUS_RESEARCH_ONLY)

    def test_invalid_signal_value_is_rejected(self):
        with self.assertRaises(ValueError):
            HypothesisSignal(
                hypothesis_id="x", symbol="EURUSD", signal="HOLD",
                reason="test", kind="STRATEGY",
            )

    def test_naive_utc_now_is_rejected(self):
        with self.assertRaises(ValueError):
            _context("EURUSD", (), datetime(2024, 1, 3, 8, 0))

    def test_every_detector_returns_a_valid_advisory_signal(self):
        bars = _flat_day(WED)
        when = datetime(2024, 1, 3, 8, 0, tzinfo=UTC)
        for item_id in DETECTORS:
            with self.subTest(hypothesis=item_id):
                signal = evaluate_hypothesis(
                    _context("EURUSD", bars, when), item_id
                )
                self.assertIsInstance(signal, HypothesisSignal)
                self.assertTrue(signal.advisory_only)
                self.assertEqual(signal.validation_stage, STATUS_RESEARCH_ONLY)
                self.assertIn(signal.signal, {SIGNAL_BUY, SIGNAL_SELL, SIGNAL_WAIT})
                self.assertTrue(signal.reason)

    def test_evaluate_symbol_only_returns_that_symbols_hypotheses(self):
        bars = _flat_day(WED)
        when = datetime(2024, 1, 3, 8, 0, tzinfo=UTC)
        signals = evaluate_symbol(_context("USDJPY", bars, when))
        self.assertEqual(len(signals), 6)
        self.assertTrue(all(s.symbol == "USDJPY" for s in signals))
        self.assertEqual(
            {s.hypothesis_id for s in signals},
            {item.hypothesis_id for item in all_playbooks()["USDJPY"].hypotheses},
        )

    def test_risk_filter_never_emits_an_entry_direction(self):
        bars = _flat_day(WED)
        when = datetime(2024, 1, 3, 8, 0, tzinfo=UTC)
        signal = evaluate_hypothesis(
            _context("USDJPY", bars, when, headline_risk=True),
            "usdjpy_intervention_risk_filter",
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertEqual(signal.kind, KIND_RISK_FILTER)
        self.assertEqual(signal.risk_multiplier, 0.0)

    def test_risk_filter_intervention_proximity_scales_size(self):
        bars = _flat_day(WED, base=150.0)
        when = datetime(2024, 1, 3, 8, 0, tzinfo=UTC)
        cases = (
            (150.001, 0.0),   # at/above the 150.00 multi-year high
            (149.990, 0.5),   # within 3 ATR below the high
            (140.000, 1.0),   # far away
        )
        for price, expected in cases:
            with self.subTest(price=price):
                signal = evaluate_hypothesis(
                    _context("USDJPY", bars, when, multi_year_high=150.0,
                             price=price, atr=0.01, spread=0.0001),
                    "usdjpy_intervention_risk_filter",
                )
                self.assertEqual(signal.signal, SIGNAL_WAIT)
                self.assertEqual(signal.risk_multiplier, expected)


class FailClosedTests(unittest.TestCase):
    def setUp(self):
        self.bars = _flat_day(WED)
        self.when = datetime(2024, 1, 3, 8, 0, tzinfo=UTC)

    def test_missing_spread_or_atr_fails_closed(self):
        for overrides in ({"spread": None}, {"atr": None}, {"spread": float("nan")}):
            with self.subTest(overrides=overrides):
                signal = evaluate_hypothesis(
                    _context("EURUSD", self.bars, self.when, **overrides),
                    "eur_asian_sweep_mss_london",
                )
                self.assertEqual(signal.signal, SIGNAL_WAIT)
                self.assertFalse(signal.inputs_ready)
                self.assertTrue(signal.missing_inputs)

    def test_extreme_spread_regime_withholds_the_signal(self):
        signal = evaluate_hypothesis(
            _context("EURUSD", self.bars, self.when, spread=0.01, atr=0.001),
            "eur_asian_sweep_mss_london",
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertIn("Extreme spread", signal.reason)

    def test_missing_external_feed_fails_closed(self):
        signal = evaluate_hypothesis(
            _context("USDJPY", self.bars, datetime(2024, 1, 3, 14, 0, tzinfo=UTC)),
            "usdjpy_us10y_alignment",
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertIn("US10Y", signal.missing_inputs)
        self.assertFalse(signal.inputs_ready)

    def test_coarse_timeframe_fails_closed_for_tick_hypotheses(self):
        signal = evaluate_hypothesis(
            _context("USDJPY", self.bars, datetime(2024, 1, 5, 0, 30, tzinfo=UTC),
                     timeframe_minutes=5),
            "usdjpy_gotobi_fix_bias",
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertIn("tick data", signal.missing_inputs)

    def test_outside_calendar_days_fails_closed(self):
        when = datetime(2024, 1, 6, 0, 30, tzinfo=UTC)  # day 6, not Gotobi
        signal = evaluate_hypothesis(
            _context("USDJPY", self.bars, when, timeframe_minutes=1),
            "usdjpy_gotobi_fix_bias",
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertIn("calendar days", signal.reason)

    def test_outside_utc_session_window_fails_closed(self):
        when = datetime(2024, 1, 3, 22, 0, tzinfo=UTC)
        signal = evaluate_hypothesis(
            _context("EURUSD", self.bars, when), "eur_asian_sweep_mss_london"
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertIn("Outside the UTC session window", signal.reason)
        self.assertTrue(signal.inputs_ready, "a valid no-setup WAIT has ready inputs")

    def test_insufficient_bars_fails_closed(self):
        signal = evaluate_hypothesis(
            _context("EURUSD", self.bars[:5], self.when),
            "eur_asian_sweep_mss_london",
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertIn("OHLC bars", signal.missing_inputs)

    def test_malformed_bars_fail_closed_without_raising(self):
        broken = (_bar(_epoch(WED, 0), float("nan"), 1.2, 1.0, 1.1),) * 40
        signal = evaluate_hypothesis(
            _context("EURUSD", broken, self.when), "eur_asian_sweep_mss_london"
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertTrue(signal.reason)

    def test_normal_no_setup_wait_is_not_reported_as_missing_inputs(self):
        signal = evaluate_hypothesis(
            _context("EURUSD", self.bars, self.when), "eur_asian_sweep_mss_london"
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertTrue(signal.inputs_ready)
        self.assertEqual(signal.missing_inputs, ())

    def test_broker_offset_shifts_bar_times_back_to_utc(self):
        # Bar stamped 10:00 broker time with a +2h broker offset is 08:00 UTC.
        ts = int(datetime(2024, 1, 3, 10, 0, tzinfo=UTC).timestamp())
        bars = tuple(_bar(ts + i * 300, 1.1, 1.101, 1.099, 1.1002) for i in range(40))
        when = datetime(2024, 1, 3, 8, 0, tzinfo=UTC)
        signal = evaluate_hypothesis(
            _context("EURUSD", bars, when, broker_offset_hours=2.0),
            "eur_asian_sweep_mss_london",
        )
        self.assertIn(signal.signal, {SIGNAL_BUY, SIGNAL_SELL, SIGNAL_WAIT})
        self.assertNotIn("Outside the UTC session window", signal.reason)


class DirectionalDetectorTests(unittest.TestCase):
    """Prove the detectors actually compute directions, not just WAIT."""

    def test_asian_sweep_plus_mss_emits_buy(self):
        bars = list(_flat_day(WED))
        bars[84] = _bar(_epoch(WED, 420), 1.1000, 1.1005, 1.0980, 1.1005)
        bars[85] = _bar(_epoch(WED, 425), 1.1005, 1.1040, 1.1000, 1.1035)
        signal = evaluate_hypothesis(
            _context("EURUSD", tuple(bars[:86]),
                     datetime(2024, 1, 3, 7, 10, tzinfo=UTC)),
            "eur_asian_sweep_mss_london",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)
        self.assertIn("MSS", signal.reason)

    def test_london_orb_breakout_emits_buy(self):
        bars = list(_flat_day(WED))
        for i in range(72, 84):  # 06:00-07:00 opening range
            bars[i] = _bar(_epoch(WED, i * 5), 1.1000, 1.1010, 1.0990, 1.1002)
        bars[86] = _bar(_epoch(WED, 430), 1.1015, 1.1035, 1.1010, 1.1030)
        signal = evaluate_hypothesis(
            _context("XAUUSD", tuple(bars[:87]),
                     datetime(2024, 1, 3, 7, 15, tzinfo=UTC)),
            "xau_london_orb",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)
        self.assertIn("opposite side", signal.reason)

    def test_orb_rejects_a_dead_narrow_range(self):
        bars = list(_flat_day(WED))
        for i in range(72, 84):
            bars[i] = _bar(_epoch(WED, i * 5), 1.1000, 1.10001, 1.09999, 1.1000)
        signal = evaluate_hypothesis(
            _context("XAUUSD", tuple(bars[:87]),
                     datetime(2024, 1, 3, 7, 15, tzinfo=UTC)),
            "xau_london_orb",
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertIn("too narrow", signal.reason)

    def test_mean_reversion_fade_emits_buy_at_lower_band(self):
        bars = []
        for i in range(60):
            base = 1.1200 - 0.0002 * i
            if i == 59:
                base -= 0.0040  # sharp drop below the lower Bollinger band
            bars.append(_bar(_epoch(WED, i * 5), base, base + 0.0003,
                             base - 0.0003, base))
        signal = evaluate_hypothesis(
            _context("EURUSD", tuple(bars),
                     datetime(2024, 1, 3, 4, 55, tzinfo=UTC)),
            "eur_asian_range_fade",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)

    def test_gotobi_day_emits_long_bias_on_m1(self):
        bars = tuple(
            _bar(_epoch(FRI5, i), 150.0, 150.02, 149.98, 150.01)
            for i in range(60)
        )
        signal = evaluate_hypothesis(
            _context("USDJPY", bars, datetime(2024, 1, 5, 0, 30, tzinfo=UTC),
                     timeframe_minutes=1, atr=0.01),
            "usdjpy_gotobi_fix_bias",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)
        self.assertIn("Tokyo fix", signal.reason)

    def test_yield_alignment_emits_buy_when_feed_and_price_rise(self):
        bars = []
        for i in range(60):
            base = 150.0 + 0.01 * i
            bars.append(_bar(_epoch(WED, 780 + i * 5), base, base + 0.02,
                             base - 0.02, base + 0.01))
        feed = tuple(3.90 + 0.002 * i for i in range(20))
        signal = evaluate_hypothesis(
            _context("USDJPY", tuple(bars),
                     datetime(2024, 1, 3, 14, 0, tzinfo=UTC),
                     external_feeds={"US10Y": feed}, atr=0.05),
            "usdjpy_us10y_alignment",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)

    def test_round_number_rejection_emits_buy(self):
        bars = list(_flat_day(WED, base=150.0))
        bars[-1] = _bar(_epoch(WED, 1435), 150.002, 150.010, 149.960, 150.004)
        signal = evaluate_hypothesis(
            _context("USDJPY", tuple(bars),
                     datetime(2024, 1, 3, 8, 0, tzinfo=UTC),
                     atr=0.05, price=150.004),
            "usdjpy_round_number_reaction",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)
        self.assertIn("150.00", signal.reason)

    def test_post_news_retest_emits_buy_on_m1(self):
        when = datetime(2024, 1, 3, 13, 40, tzinfo=UTC)
        event_at = int((when - timedelta(minutes=10)).timestamp())
        bars = []
        for i in range(60):
            base = 2000.0 + 0.2 * i
            bars.append(_bar(int((when - timedelta(minutes=59 - i)).timestamp()),
                             base, base + 0.5, base - 0.5, base + 0.1))
        bars[-1] = _bar(int(when.timestamp()), 2000.0, 2001.0, 1995.0, 2000.8)
        signal = evaluate_hypothesis(
            _context("XAUUSD", tuple(bars), when, timeframe_minutes=1,
                     atr=1.0, events=(HypothesisEvent(event_at, "CPI"),)),
            "xau_post_news_retest",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)

    def test_post_news_retest_without_events_fails_closed(self):
        bars = tuple(_bar(_epoch(WED, i), 2000.0, 2001.0, 1999.0, 2000.2)
                     for i in range(60))
        signal = evaluate_hypothesis(
            _context("XAUUSD", bars, datetime(2024, 1, 3, 13, 40, tzinfo=UTC),
                     timeframe_minutes=1, atr=1.0),
            "xau_post_news_retest",
        )
        self.assertEqual(signal.signal, SIGNAL_WAIT)
        self.assertIn("event timestamp", signal.missing_inputs)

    def test_ny_opening_range_momentum_emits_buy(self):
        when = datetime(2024, 1, 3, 14, 0, tzinfo=UTC)
        bars = []
        for i in range(60):
            minute = 810 + i  # 13:30 onwards, M1
            base = 2000.0 + (0.05 * i if i < 15 else 0.8 + 0.1 * (i - 15))
            bars.append(_bar(_epoch(WED, minute), base, base + 0.3,
                             base - 0.3, base + 0.1))
        signal = evaluate_hypothesis(
            _context("XAUUSD", tuple(bars), when, timeframe_minutes=1, atr=1.0),
            "xau_ny_open_momentum",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)

    def test_judas_swing_fades_a_fake_break(self):
        bars = list(_flat_day(WED))
        # 07:00 fake break above the Asian high, then back inside with a
        # bearish rejection as the last bar.
        bars[84] = _bar(_epoch(WED, 420), 1.1002, 1.1030, 1.1000, 1.1025)
        # Bearish rejection that closes back INSIDE the Asian range.
        bars[85] = _bar(_epoch(WED, 425), 1.1000, 1.1030, 1.0988, 1.0995)
        signal = evaluate_hypothesis(
            _context("GBPUSD", tuple(bars[:86]),
                     datetime(2024, 1, 3, 7, 10, tzinfo=UTC)),
            "gbp_judas_swing",
        )
        self.assertEqual(signal.signal, SIGNAL_SELL)

    def test_prior_day_sweep_reversal_emits_buy(self):
        prior = list(_flat_day(date(2024, 1, 2), base=1.1050))
        today = list(_flat_day(WED))
        # Prior-day range is 1.1040-1.1060. Sweep the low and reclaim it,
        # then print a bullish rejection wick on the final bar.
        today[98] = _bar(_epoch(WED, 490), 1.1050, 1.1055, 1.1030, 1.1048)
        today[99] = _bar(_epoch(WED, 495), 1.1045, 1.1050, 1.1035, 1.1049)
        bars = tuple(prior + today[:100])
        signal = evaluate_hypothesis(
            _context("EURUSD", bars, datetime(2024, 1, 3, 8, 20, tzinfo=UTC)),
            "eur_prior_day_sweep_reversal",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)

    def test_session_continuation_emits_buy(self):
        bars = list(_flat_day(WED))
        for i in range(84, 168):  # 07:00-14:00 rising trend
            base = 1.1000 + 0.0004 * (i - 84)
            bars[i] = _bar(_epoch(WED, i * 5), base, base + 0.0010,
                           base - 0.0005, base + 0.0006)
        final = 1.1000 + 0.0004 * (167 - 84)
        bars[167] = _bar(_epoch(WED, 167 * 5), final, final + 0.0010,
                         final - 0.0005, final + 0.0030)  # M5 breakout
        signal = evaluate_hypothesis(
            _context("EURUSD", tuple(bars[:168]),
                     datetime(2024, 1, 3, 14, 0, tzinfo=UTC)),
            "eur_london_ny_overlap_breakout",
        )
        self.assertEqual(signal.signal, SIGNAL_BUY)

    def test_late_london_fade_emits_sell(self):
        bars = list(_flat_day(WED))
        for i in range(84, 180):  # 07:00-15:00 rising into the fix
            base = 1.1000 + 0.0003 * (i - 84)
            bars[i] = _bar(_epoch(WED, i * 5), base, base + 0.0008,
                           base - 0.0004, base + 0.0005)
        bars[185] = _bar(_epoch(WED, 925), 1.1260, 1.1310, 1.1250, 1.1255)
        signal = evaluate_hypothesis(
            _context("GBPUSD", tuple(bars[:186]),
                     datetime(2024, 1, 3, 15, 30, tzinfo=UTC)),
            "gbp_late_london_fade",
        )
        self.assertEqual(signal.signal, SIGNAL_SELL)

    def test_atr_from_bars_returns_none_on_short_series(self):
        self.assertIsNone(atr_from_bars(_flat_day(WED)[:5]))


class PairAgentOwnershipTests(unittest.TestCase):
    def test_each_agent_owns_detectors_for_its_own_hypotheses(self):
        for symbol in PLAYBOOK_SYMBOLS:
            with self.subTest(symbol=symbol):
                agent = PairResearchAgent(symbol)
                expected = tuple(
                    item.hypothesis_id
                    for item in all_playbooks()[symbol].hypotheses
                )
                self.assertEqual(agent.hypothesis_ids(), expected)
                self.assertEqual(
                    tuple(spec.hypothesis_id for spec in agent.playbook_detectors()),
                    expected,
                )

    def test_agent_evaluates_only_its_own_symbol(self):
        agent = PairResearchAgent("EURUSD")
        bars = _flat_day(WED)
        signals = agent.evaluate_playbook(
            _context("EURUSD", bars, datetime(2024, 1, 3, 8, 0, tzinfo=UTC))
        )
        self.assertEqual(len(signals), 5)
        self.assertTrue(all(s.symbol == "EURUSD" for s in signals))
        self.assertTrue(all(s.advisory_only for s in signals))

    def test_agent_rejects_a_foreign_symbol(self):
        agent = PairResearchAgent("XAUUSD")
        with self.assertRaises(ValueError):
            agent.evaluate_playbook(
                _context("GBPUSD", _flat_day(WED),
                         datetime(2024, 1, 3, 8, 0, tzinfo=UTC))
            )

    def test_agent_defaults_to_its_own_symbol_when_context_is_blank(self):
        agent = PairResearchAgent("USDJPY")
        signals = agent.evaluate_playbook(
            _context("", _flat_day(WED), datetime(2024, 1, 3, 8, 0, tzinfo=UTC))
        )
        self.assertEqual(len(signals), 6)
        self.assertTrue(all(s.symbol == "USDJPY" for s in signals))

    def test_agent_analysis_remains_independent_of_research_signals(self):
        # The research engine must never alter the governed strategy id.
        agent = PairResearchAgent("EURUSD")
        analysis = agent.analyze("EURUSD", (), server_now=None)
        self.assertEqual(analysis.signal, "WAIT")
        self.assertEqual(analysis.strategy_id, "mtf_sma_baseline")
        self.assertIn(analysis.strategy_id, STRATEGY_CANDIDATES)


class ReplayTests(unittest.TestCase):
    def _write_csv(self, path: Path, *, rows: int = 150, spread: bool = True):
        import csv

        start = datetime(2024, 1, 2, 0, 0, tzinfo=UTC)
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["timestamp", "open", "high", "low", "close",
                             "spread", "us10y", "event"])
            for i in range(rows):
                base = 1.1000 + 0.0001 * i
                writer.writerow([
                    int((start + timedelta(minutes=5 * i)).timestamp()),
                    round(base, 5), round(base + 0.0006, 5),
                    round(base - 0.0006, 5), round(base + 0.0002, 5),
                    0.0001 if spread else "",
                    round(3.9 + 0.001 * i, 4),
                    "CPI" if i == 100 else "",
                ])

    def test_csv_loader_accepts_epoch_and_optional_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bars.csv"
            self._write_csv(path)
            data = load_ohlc_csv(path)
        self.assertEqual(len(data.bars), 150)
        self.assertEqual(data.spreads[0], 0.0001)
        self.assertEqual(len(data.yields), 150)
        self.assertEqual(len(data.events), 1)

    def test_csv_loader_rejects_missing_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.csv"
            path.write_text("timestamp,open,high,low\n1,1,2,0\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_ohlc_csv(path)

    def test_csv_loader_rejects_malformed_ohlc(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.csv"
            path.write_text(
                "timestamp,open,high,low,close\n1,1,0,2,1\n", encoding="utf-8"
            )
            with self.assertRaises(ValueError):
                load_ohlc_csv(path)

    def test_csv_loader_rejects_unsorted_bars(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.csv"
            path.write_text(
                "timestamp,open,high,low,close\n2,1,2,0,1\n1,1,2,0,1\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_ohlc_csv(path)

    def test_csv_loader_accepts_iso8601_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "iso.csv"
            path.write_text(
                "timestamp,open,high,low,close\n"
                "2024-01-02T00:00:00Z,1,2,0,1\n"
                "2024-01-02T00:05:00Z,1,2,0,1\n",
                encoding="utf-8",
            )
            data = load_ohlc_csv(path)
        self.assertEqual(len(data.bars), 2)

    def test_replay_produces_an_audit_for_every_detector(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bars.csv"
            self._write_csv(path)
            report = replay_symbol("EURUSD", load_ohlc_csv(path),
                                   warmup_bars=100)
        self.assertEqual(len(report.audits), 5)
        self.assertEqual(report.validation_stage, STATUS_RESEARCH_ONLY)
        self.assertGreater(report.bars_evaluated, 0)
        self.assertTrue(all(a.wait >= 0 for a in report.audits))
        self.assertTrue(all(a.top_reasons for a in report.audits))

    def test_replay_counts_missing_spread_when_no_assumption_is_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bars.csv"
            self._write_csv(path, spread=False)
            report = replay_symbol("EURUSD", load_ohlc_csv(path),
                                   warmup_bars=100)
        # Session-window gates run before the quote check, so only detectors
        # that actually reach the quote check report a missing spread. No
        # hypothesis may emit a direction without a usable spread, though.
        self.assertTrue(all(a.buy == 0 and a.sell == 0 for a in report.audits))
        always_active = next(
            a for a in report.audits if a.hypothesis_id == "eur_h4_ema50_pullback"
        )
        self.assertGreater(always_active.missing_inputs, 0)

    def test_replay_is_explicitly_not_a_performance_backtest(self):
        text = format_replay(
            replay_symbol("EURUSD", ReplayBarData(
                bars=_flat_day(WED), spreads=(0.0001,) * 288,
                yields=(), events=(), multi_year_high=None,
            ), warmup_bars=100)
        )
        self.assertIn(REPLAY_DISCLAIMER, text)
        self.assertIn("not a performance backtest", text)
        self.assertIn("RESEARCH_ONLY_UNVALIDATED", text)

    def test_replay_rejects_unknown_symbols(self):
        with self.assertRaises(ValueError):
            replay_symbol("NOTREAL", ReplayBarData((), (), (), (), None))


class CliTests(unittest.TestCase):
    @staticmethod
    def _run(*args: str) -> tuple[int, str]:
        result = subprocess.run(
            [sys.executable, str(CLI), *args],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        )
        return result.returncode, result.stdout + result.stderr

    def test_detectors_flag_prints_complete_registry(self):
        code, output = self._run("--detectors")
        self.assertEqual(code, 0)
        self.assertIn("Missing detectors: 0", output)
        self.assertIn("NOT LIVE-READY", output)
        for item_id in DETECTORS:
            self.assertIn(item_id, output)

    def test_detectors_json_is_complete_and_advisory(self):
        code, output = self._run("--detectors", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertTrue(payload["advisory_only"])
        self.assertEqual(payload["missing_detectors"], [])
        self.assertEqual(len(payload["detectors"]), 22)

    def test_default_json_now_includes_detectors(self):
        code, output = self._run("--json", "--symbol", "EURUSD")
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(len(payload["detectors"]), 22)

    def test_replay_requires_a_symbol(self):
        code, output = self._run("--replay", "does_not_exist.csv")
        self.assertNotEqual(code, 0)
        self.assertIn("--replay requires --symbol", output)

    def test_replay_missing_file_reports_an_error(self):
        code, output = self._run("--symbol", "EURUSD", "--replay",
                                 "does_not_exist.csv")
        self.assertEqual(code, 1)
        self.assertIn("ERROR:", output)

    def test_replay_cli_emits_the_signal_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bars.csv"
            start = datetime(2024, 1, 2, 0, 0, tzinfo=UTC)
            with path.open("w", newline="", encoding="utf-8") as handle:
                import csv

                writer = csv.writer(handle)
                writer.writerow(["timestamp", "open", "high", "low", "close"])
                for i in range(130):
                    base = 1.1000 + 0.0001 * i
                    writer.writerow([
                        int((start + timedelta(minutes=5 * i)).timestamp()),
                        round(base, 5), round(base + 0.0006, 5),
                        round(base - 0.0006, 5), round(base + 0.0002, 5),
                    ])
            code, output = self._run("--symbol", "EURUSD", "--replay", str(path),
                                     "--assumed-spread", "0.0001")
        self.assertEqual(code, 0)
        self.assertIn("SIGNAL AUDIT", output)
        self.assertIn("not a performance backtest", output)
        self.assertIn("eur_asian_sweep_mss_london", output)


if __name__ == "__main__":
    unittest.main()
