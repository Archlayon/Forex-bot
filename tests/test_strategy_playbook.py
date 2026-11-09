"""Offline tests for the per-symbol research playbook and shared EA filters.

Covers the declarative catalog, the pure shared-filter policy, the durable
per-setup daily counter, PairResearchAgent annotations and the read-only CLI.
No MT5, no network, no orders and no Tkinter.
"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import run_strategy_playbook
from desk_agents import Candle, PairResearchAgent
from desk_setup_limits import DailySetupTradeCap
from desk_strategy import STRATEGY_CANDIDATES
from desk_strategy_playbook import (
    BROKER_TIME_NOTE,
    DEFAULT_SHARED_FILTER_POLICY,
    KAMPALA_UTC_OFFSET_HOURS,
    KIND_RISK_FILTER,
    KIND_STRATEGY,
    PLAYBOOK_SYMBOLS,
    STATUS_NO_PLAYBOOK,
    STATUS_RESEARCH_ONLY,
    TIMEZONE_NOTE,
    VALIDATION_NOTE,
    StrategyHypothesis,
    UTCWindow,
    all_playbooks,
    atr_percentile_rank,
    empty_playbook,
    evaluate_shared_filters,
    format_shared_filter_policy,
    format_symbol_playbook,
    playbook_fields,
    playbook_to_dict,
    shared_filters_to_dict,
    shifted_window_label,
    symbol_playbook,
    utc_trade_date,
)


def _clean_policy_inputs(**overrides):
    options = dict(
        utc_weekday=2,          # Wednesday
        utc_hour=10,
        spread=0.0001,
        atr=0.001,
        atr_percentile=50.0,
        high_impact_event=False,
        setup_trades_today=0,
        risk_guard_allows_new_entries=True,
    )
    options.update(overrides)
    return options


def _decision(**overrides):
    return evaluate_shared_filters(
        DEFAULT_SHARED_FILTER_POLICY, **_clean_policy_inputs(**overrides)
    )


def _flat_candles(count: int = 60):
    return tuple(
        Candle(1_700_000_000 + index * 3600, 1.0, 1.01, 0.99, 1.0)
        for index in range(count)
    )


# --------------------------------------------------------------------------- #
# Research catalog: unvalidated, never a runtime strategy
# --------------------------------------------------------------------------- #

class CatalogSafetyTests(unittest.TestCase):
    def test_all_four_symbols_have_a_playbook(self):
        playbooks = all_playbooks()
        self.assertEqual(tuple(sorted(playbooks)), tuple(sorted(PLAYBOOK_SYMBOLS)))
        for symbol, playbook in playbooks.items():
            self.assertEqual(playbook.symbol, symbol)
            self.assertTrue(playbook.strategy_hypotheses)
            self.assertEqual(playbook.status, STATUS_RESEARCH_ONLY)

    def test_every_hypothesis_is_forced_research_only(self):
        for playbook in all_playbooks().values():
            for item in playbook.hypotheses:
                self.assertEqual(item.validation_stage, STATUS_RESEARCH_ONLY)
                self.assertTrue(item.requires_tick_backtest)
                self.assertTrue(item.requires_walk_forward)
                self.assertFalse(item.live_ready)
                self.assertEqual(item.symbol, playbook.symbol)

    def test_caller_cannot_construct_a_live_ready_hypothesis(self):
        item = StrategyHypothesis(
            hypothesis_id="rogue",
            symbol="EURUSD",
            name="Rogue",
            family="test",
            kind=KIND_STRATEGY,
            description="Attempted promotion via constructor arguments.",
            validation_stage="LIVE_APPROVED",
            requires_tick_backtest=False,
            requires_walk_forward=False,
        )
        self.assertEqual(item.validation_stage, STATUS_RESEARCH_ONLY)
        self.assertTrue(item.requires_tick_backtest)
        self.assertTrue(item.requires_walk_forward)
        self.assertFalse(item.live_ready)

    def test_no_hypothesis_id_can_reach_the_strategy_library(self):
        ids = {
            item.hypothesis_id
            for playbook in all_playbooks().values()
            for item in playbook.hypotheses
        }
        self.assertTrue(ids)
        self.assertEqual(ids.intersection(STRATEGY_CANDIDATES), set())

    def test_risk_filters_are_excluded_from_strategy_ids(self):
        usdjpy = symbol_playbook("USDJPY")
        self.assertEqual(
            usdjpy.risk_filter_ids, ("usdjpy_intervention_risk_filter",)
        )
        self.assertNotIn("usdjpy_intervention_risk_filter", usdjpy.strategy_ids)
        risk_filter = usdjpy.risk_filters[0]
        self.assertEqual(risk_filter.kind, KIND_RISK_FILTER)
        self.assertTrue(risk_filter.is_risk_filter)
        self.assertFalse(risk_filter.is_strategy)

    def test_unmapped_research_family_is_the_only_non_library_value(self):
        for playbook in all_playbooks().values():
            for item in playbook.hypotheses:
                self.assertIn(
                    item.research_family,
                    {"unmapped", *STRATEGY_CANDIDATES},
                )

    def test_unknown_symbol_returns_an_empty_playbook(self):
        playbook = symbol_playbook("AUDUSD")
        self.assertEqual(playbook.status, STATUS_NO_PLAYBOOK)
        self.assertEqual(playbook.strategy_ids, ())
        self.assertEqual(playbook.risk_filter_ids, ())

    def test_jpyusd_hint_points_at_the_correct_playbook(self):
        self.assertIn("USDJPY", " ".join(empty_playbook("JPYUSD").notes))

    def test_gotobi_calendar_days_are_recorded_for_usdjpy(self):
        gotobi = next(
            item for item in symbol_playbook("USDJPY").strategy_hypotheses
            if item.hypothesis_id == "usdjpy_gotobi_fix_bias"
        )
        self.assertEqual(gotobi.calendar_days, (5, 10, 15, 20, 25, 30))

    def test_invalid_hypothesis_kind_and_family_are_rejected(self):
        with self.assertRaises(ValueError):
            StrategyHypothesis(
                hypothesis_id="bad", symbol="EURUSD", name="Bad",
                family="test", kind="LIVE", description="bad kind",
            )
        with self.assertRaises(ValueError):
            StrategyHypothesis(
                hypothesis_id="bad", symbol="EURUSD", name="Bad",
                family="test", kind=KIND_STRATEGY, description="bad family",
                research_family="not_in_library",
            )

    def test_validation_and_timezone_notes_are_present(self):
        for playbook in all_playbooks().values():
            self.assertEqual(playbook.validation_note, VALIDATION_NOTE)
            self.assertEqual(playbook.timezone_note, TIMEZONE_NOTE)
            self.assertEqual(playbook.broker_time_note, BROKER_TIME_NOTE)

    def test_playbook_fields_expose_only_annotations(self):
        fields = playbook_fields(symbol_playbook("EURUSD"))
        self.assertEqual(set(fields), {
            "playbook_hypotheses", "playbook_risk_filters", "playbook_status",
        })
        self.assertEqual(fields["playbook_status"], STATUS_RESEARCH_ONLY)


# --------------------------------------------------------------------------- #
# UTC windows and broker conversion
# --------------------------------------------------------------------------- #

class UTCWindowTests(unittest.TestCase):
    def test_kampala_and_broker_offsets_shift_windows(self):
        window = UTCWindow("London", "07:00", "10:00")
        self.assertEqual(shifted_window_label(window, KAMPALA_UTC_OFFSET_HOURS), "10:00-13:00")
        self.assertEqual(shifted_window_label(window, 2.0), "09:00-12:00")

    def test_window_contains_uses_utc(self):
        window = UTCWindow("London", "07:00", "10:00")
        inside = datetime(2024, 1, 3, 8, 30, tzinfo=timezone.utc)
        outside = datetime(2024, 1, 3, 11, 0, tzinfo=timezone.utc)
        self.assertTrue(window.contains(inside))
        self.assertFalse(window.contains(outside))

    def test_weekend_is_outside_the_default_weekday_window(self):
        window = UTCWindow("London", "07:00", "10:00")
        saturday = datetime(2024, 1, 6, 8, 0, tzinfo=timezone.utc)
        self.assertFalse(window.contains(saturday))

    def test_naive_datetime_is_rejected(self):
        with self.assertRaises(ValueError):
            UTCWindow("London", "07:00", "10:00").contains(
                datetime(2024, 1, 3, 8, 0)
            )

    def test_crossing_midnight_window_is_supported(self):
        window = UTCWindow("Asia", "22:00", "02:00")
        self.assertTrue(window.crosses_midnight)
        self.assertTrue(window.contains(datetime(2024, 1, 3, 23, 0, tzinfo=timezone.utc)))
        self.assertTrue(window.contains(datetime(2024, 1, 3, 1, 0, tzinfo=timezone.utc)))

    def test_zero_length_and_invalid_windows_are_rejected(self):
        for start, end in (("07:00", "07:00"), ("25:00", "26:00"), ("oops", "10:00")):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                UTCWindow("Bad", start, end)

    def test_end_of_day_marker_is_allowed(self):
        window = UTCWindow("All day", "00:00", "24:00")
        self.assertTrue(window.contains(datetime(2024, 1, 3, 23, 59, tzinfo=timezone.utc)))

    def test_utc_trade_date_is_stable(self):
        stamp = int(datetime(2024, 1, 5, 23, 30, tzinfo=timezone.utc).timestamp())
        self.assertEqual(utc_trade_date(stamp), "2024-01-05")

    def test_formatted_output_includes_utc_local_and_broker(self):
        text = format_symbol_playbook(
            symbol_playbook("XAUUSD"), broker_offset_hours=2.0
        )
        self.assertIn("UTC 07:00-10:00", text)
        self.assertIn("Kampala 10:00-13:00", text)
        self.assertIn("Broker 09:00-12:00", text)
        self.assertIn("live-ready: False", text)


# --------------------------------------------------------------------------- #
# Shared filter policy (pure, fail-closed)
# --------------------------------------------------------------------------- #

class SharedFilterPolicyTests(unittest.TestCase):
    def test_clean_inputs_are_allowed(self):
        decision = _decision()
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.risk_multiplier, 1.0)
        self.assertEqual(decision.reasons, ())

    def test_weekend_and_late_friday_block(self):
        self.assertIn("Weekend", " ".join(_decision(utc_weekday=5).reasons))
        self.assertIn("Friday", " ".join(_decision(utc_weekday=4, utc_hour=21).reasons))
        self.assertTrue(_decision(utc_weekday=4, utc_hour=10).allowed)

    def test_invalid_utc_time_fails_closed(self):
        self.assertFalse(_decision(utc_weekday=9).allowed)
        self.assertFalse(_decision(utc_hour=99).allowed)

    def test_high_impact_news_blackout_blocks(self):
        decision = _decision(high_impact_event=True)
        self.assertFalse(decision.allowed)
        self.assertIn("-30/+20", " ".join(decision.reasons))

    def test_extreme_spread_blocks_and_elevated_spread_warns(self):
        self.assertFalse(_decision(spread=0.0005).allowed)   # 0.50 of ATR
        elevated = _decision(spread=0.0002)                  # 0.20 of ATR
        self.assertTrue(elevated.allowed)
        self.assertEqual(elevated.risk_multiplier, 0.5)
        self.assertTrue(elevated.warnings)

    def test_missing_or_invalid_spread_and_atr_fail_closed(self):
        for overrides in (
            {"spread": None}, {"atr": None}, {"spread": 0.0},
            {"atr": -1.0}, {"spread": float("nan")},
        ):
            with self.subTest(overrides=overrides):
                self.assertFalse(_decision(**overrides).allowed)

    def test_unknown_atr_percentile_fails_closed(self):
        self.assertFalse(_decision(atr_percentile=None).allowed)
        self.assertFalse(_decision(atr_percentile=float("inf")).allowed)

    def test_dead_and_spike_atr_regimes_block(self):
        self.assertFalse(_decision(atr_percentile=5.0).allowed)
        self.assertFalse(_decision(atr_percentile=99.0).allowed)

    def test_daily_cap_and_missing_counter_fail_closed(self):
        self.assertFalse(_decision(setup_trades_today=2).allowed)
        self.assertFalse(_decision(setup_trades_today=None).allowed)
        self.assertFalse(_decision(setup_trades_today=-1).allowed)
        self.assertTrue(_decision(setup_trades_today=1).allowed)

    def test_risk_guard_veto_is_carried_into_the_policy(self):
        decision = _decision(risk_guard_allows_new_entries=False)
        self.assertFalse(decision.allowed)
        self.assertIn("guard", " ".join(decision.reasons))

    def test_blocked_decision_has_zero_risk_multiplier(self):
        self.assertEqual(_decision(utc_weekday=5).risk_multiplier, 0.0)

    def test_policy_rejects_invalid_configuration(self):
        for changes in (
            {"max_trades_per_day_per_setup": 3},
            {"max_spread_atr_ratio_extreme": 0.10},
            {"min_atr_percentile": 99.0},
            {"friday_no_new_entries_after_utc_hour": 24},
            {"max_spread_atr_ratio_elevated": float("nan")},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(DEFAULT_SHARED_FILTER_POLICY, **changes)

    def test_custom_policy_is_honoured_by_the_agent(self):
        policy = replace(DEFAULT_SHARED_FILTER_POLICY, max_trades_per_day_per_setup=1)
        agent = PairResearchAgent("EURUSD", shared_filter_policy=policy)
        decision = agent.evaluate_shared_filters(**_clean_policy_inputs(setup_trades_today=1))
        self.assertFalse(decision.allowed)

    def test_shared_filter_output_lists_runtime_bindings(self):
        text = format_shared_filter_policy()
        self.assertIn("Runtime bindings", text)
        self.assertIn("DailySetupTradeCap + FOREX_SHARED_FILTERS", text)
        self.assertIn("ExitPolicy", text)

    def test_shared_filters_to_dict_is_json_serialisable(self):
        json.dumps(shared_filters_to_dict())


class AtrPercentileRankTests(unittest.TestCase):
    def test_flat_history_lands_near_the_middle(self):
        candles = _flat_candles()
        rank = atr_percentile_rank(
            tuple(c.high for c in candles),
            tuple(c.low for c in candles),
            tuple(c.close for c in candles),
        )
        self.assertIsNotNone(rank)
        self.assertEqual(rank, 50.0)

    def test_a_volatility_spike_ranks_high(self):
        candles = list(_flat_candles())
        candles[-1] = Candle(candles[-1].timestamp, 1.0, 1.30, 0.70, 1.0)
        rank = atr_percentile_rank(
            tuple(c.high for c in candles),
            tuple(c.low for c in candles),
            tuple(c.close for c in candles),
        )
        self.assertGreater(rank, 95.0)

    def test_insufficient_history_returns_none(self):
        self.assertIsNone(atr_percentile_rank([1.01] * 5, [0.99] * 5, [1.0] * 5))

    def test_non_finite_values_return_none(self):
        candles = _flat_candles()
        highs = [c.high for c in candles]
        highs[-1] = float("nan")
        self.assertIsNone(atr_percentile_rank(highs, [c.low for c in candles], [c.close for c in candles]))

    def test_invalid_parameters_return_none(self):
        candles = _flat_candles()
        self.assertIsNone(atr_percentile_rank(
            [c.high for c in candles], [c.low for c in candles],
            [c.close for c in candles], period=0,
        ))

    def test_matches_the_strategy_library_atr_definition(self):
        from desk_strategy import atr as library_atr

        candles = _flat_candles()
        self.assertAlmostEqual(library_atr(candles), 0.02)


# --------------------------------------------------------------------------- #
# Durable per-setup daily counter
# --------------------------------------------------------------------------- #

class DailySetupTradeCapTests(unittest.TestCase):
    KEY = dict(
        trade_date="2024-01-03",
        account_login=77,
        symbol="EURUSD",
        setup_id="mtf_sma_baseline",
    )

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.path = Path(self._temporary.name) / "nested" / "counts.sqlite3"
        self.store = DailySetupTradeCap(self.path)

    def test_count_starts_at_zero(self):
        self.assertEqual(self.store.count(**self.KEY), 0)
        self.assertTrue(self.path.exists())

    def test_record_increments_and_returns_the_new_count(self):
        first = self.store.record(**self.KEY)
        second = self.store.record(**self.KEY)
        self.assertEqual(first.attempts, 1)
        self.assertEqual(second.attempts, 2)
        self.assertEqual(self.store.count(**self.KEY), 2)

    def test_keys_are_scoped_by_date_account_symbol_and_setup(self):
        self.store.record(**self.KEY)
        for field, value in (
            ("trade_date", "2024-01-04"),
            ("account_login", 88),
            ("symbol", "GBPUSD"),
            ("setup_id", "trend_breakout"),
        ):
            other = dict(self.KEY, **{field: value})
            self.assertEqual(self.store.count(**other), 0)

    def test_symbol_is_normalised_to_uppercase(self):
        self.store.record(**dict(self.KEY, symbol="eurusd"))
        self.assertEqual(self.store.count(**self.KEY), 1)

    def test_state_survives_a_restart(self):
        self.store.record(**self.KEY)
        restarted = DailySetupTradeCap(self.path)
        self.assertEqual(restarted.count(**self.KEY), 1)

    def test_invalid_key_is_rejected(self):
        for field, value in (
            ("trade_date", "03-01-2024"),
            ("symbol", ""),
            ("setup_id", ""),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.store.record(**dict(self.KEY, **{field: value}))

    def test_module_has_a_default_filename(self):
        from desk_setup_limits import DEFAULT_FILENAME
        self.assertEqual(DEFAULT_FILENAME, "daily_setup_trade_counts.sqlite3")


# --------------------------------------------------------------------------- #
# Per-symbol agent ownership
# --------------------------------------------------------------------------- #

class PairAgentPlaybookTests(unittest.TestCase):
    def test_each_agent_owns_its_matching_playbook(self):
        for symbol in PLAYBOOK_SYMBOLS:
            agent = PairResearchAgent(symbol)
            self.assertEqual(agent.playbook.symbol, symbol)
            self.assertEqual(
                agent.playbook_hypothesis_ids(symbol),
                agent.playbook.strategy_ids,
            )
            self.assertTrue(agent.strategy_hypotheses(symbol))

    def test_mismatched_playbook_is_rejected(self):
        with self.assertRaises(ValueError):
            PairResearchAgent("EURUSD", playbook=symbol_playbook("GBPUSD"))

    def test_unknown_symbol_agent_has_no_playbook_annotations(self):
        agent = PairResearchAgent("AUDUSD")
        self.assertEqual(agent.playbook_for("AUDUSD").status, STATUS_NO_PLAYBOOK)
        self.assertEqual(agent.playbook_hypothesis_ids(), ())

    def test_wait_analysis_still_carries_playbook_annotations(self):
        # Regression: an early WAIT return must not lose the playbook, and the
        # emit() helper must construct a PairAnalysis rather than recurse.
        agent = PairResearchAgent("EURUSD")
        analysis = agent.analyze("EURUSD", (), server_now=None)
        self.assertEqual(analysis.signal, "WAIT")
        self.assertEqual(analysis.playbook_status, STATUS_RESEARCH_ONLY)
        self.assertEqual(
            analysis.playbook_hypotheses, agent.playbook.strategy_ids
        )

    def test_non_finite_candle_branch_carries_playbook_annotations(self):
        agent = PairResearchAgent("GBPUSD")
        bad = Candle(1_700_000_000, float("nan"), 1.01, 0.99, 1.0)
        analysis = agent.analyze("GBPUSD", (bad,), server_now=1_700_000_300)
        self.assertEqual(analysis.signal, "WAIT")
        self.assertEqual(analysis.playbook_status, STATUS_RESEARCH_ONLY)

    def test_playbook_for_another_symbol_does_not_leak(self):
        agent = PairResearchAgent("EURUSD")
        self.assertEqual(agent.playbook_for("GBPUSD").symbol, "GBPUSD")
        self.assertEqual(agent.playbook.symbol, "EURUSD")


# --------------------------------------------------------------------------- #
# Read-only CLI
# --------------------------------------------------------------------------- #

class PlaybookCliTests(unittest.TestCase):
    @staticmethod
    def _run(argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = run_strategy_playbook.main(argv)
        return code, buffer.getvalue()

    def test_default_output_is_explicitly_research_only(self):
        code, output = self._run([])
        self.assertEqual(code, 0)
        self.assertIn("NOT LIVE-READY", output)
        self.assertIn(VALIDATION_NOTE, output)
        self.assertIn(TIMEZONE_NOTE, output)
        for symbol in PLAYBOOK_SYMBOLS:
            self.assertIn(symbol, output)
        self.assertIn("Shared EA filters", output)

    def test_symbol_filter_shows_only_that_symbol(self):
        _, output = self._run(["--symbol", "XAUUSD"])
        self.assertIn("XAUUSD", output)
        self.assertNotIn("USDJPY —", output)

    def test_shared_filters_only_output(self):
        _, output = self._run(["--shared-filters"])
        self.assertIn("Shared EA filters", output)
        self.assertNotIn("XAUUSD —", output)

    def test_json_payload_has_all_playbooks_and_policy(self):
        _, output = self._run(["--json", "--symbol", "EURUSD"])
        payload = json.loads(output)
        self.assertEqual(payload["status"], STATUS_RESEARCH_ONLY)
        self.assertEqual(len(payload["playbooks"]), 1)
        self.assertEqual(payload["playbooks"][0]["symbol"], "EURUSD")
        self.assertIn("shared_filters", payload)
        self.assertFalse(
            any(item["live_ready"] for item in payload["playbooks"][0]["hypotheses"])
        )

    def test_broker_offset_appears_in_json_windows(self):
        _, output = self._run([
            "--json", "--symbol", "USDJPY", "--broker-offset-hours", "2",
        ])
        payload = json.loads(output)
        self.assertEqual(payload["broker_offset_hours"], 2.0)
        windows = [
            window
            for item in payload["playbooks"][0]["hypotheses"]
            for window in item["windows"]
        ]
        self.assertTrue(any("broker" in window for window in windows))

    def test_invalid_offset_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                run_strategy_playbook.main(["--local-offset-hours", "99"])

    def test_to_dict_helpers_are_json_serialisable(self):
        json.dumps(playbook_to_dict(symbol_playbook("EURUSD")))

    def test_cli_never_connects_to_mt5(self):
        # The module must not import the order-capable gateway at all.
        source = Path(run_strategy_playbook.__file__).read_text(encoding="utf-8")
        self.assertNotIn("mt5_demo", source)
        self.assertNotIn("place_demo_buy", source)


if __name__ == "__main__":
    unittest.main()
