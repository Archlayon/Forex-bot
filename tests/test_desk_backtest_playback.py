import unittest
from collections import Counter
from dataclasses import fields
from unittest.mock import patch

from desk_agents import Candle
from desk_backtest_journal import BacktestSetup
from desk_backtest import (
    BacktestCosts,
    BacktestDiagnostics,
    BacktestMetrics,
    BacktestTrade,
    _simulate_window_trades,
    run_strategy_validation,
)
from run_strategy_backtest import fmt_diagnostics


class BacktestPlaybackTests(unittest.TestCase):
    @staticmethod
    def _small_candles() -> tuple[Candle, ...]:
        return tuple(
            Candle(
                timestamp=index * 300,
                open=1.0,
                high=1.0001,
                low=0.9999,
                close=1.0,
                spread_points=10,
            )
            for index in range(6)
        )

    @staticmethod
    def _validation_timeframes() -> tuple[tuple[Candle, ...], ...]:
        count = 30

        def series(period: int, start: int = 0) -> tuple[Candle, ...]:
            return tuple(
                Candle(
                    timestamp=start + index * period,
                    open=1.0,
                    high=1.0001,
                    low=0.9999,
                    close=1.0,
                    spread_points=10,
                )
                for index in range(count)
            )

        daily = series(86_400)
        m5 = series(300, start=count * 86_400)
        return daily, series(14_400), series(3_600), series(1_800), series(900), m5

    @staticmethod
    def _completed_higher_timeframes() -> tuple[tuple[Candle, ...], ...]:
        return tuple(
            (
                Candle(
                    timestamp=-period,
                    open=1.0,
                    high=1.0001,
                    low=0.9999,
                    close=1.0,
                    spread_points=10,
                ),
            )
            for period in (86_400, 14_400, 3_600, 1_800, 900)
        )

    def test_diagnostics_separate_open_position_from_missing_signal(self):
        candles = self._small_candles()
        higher_timeframes = self._completed_higher_timeframes()
        diagnostics: Counter[str] = Counter()
        with (
            patch("desk_backtest.SLOW_PERIOD", 1),
            patch("desk_backtest._atr", return_value=0.001),
            patch("desk_backtest.strategy_signal", side_effect=("BUY", None)),
        ):
            trades, unresolved = _simulate_window_trades(
                *higher_timeframes,
                candles,
                start_index=2,
                end_index=5,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=1,
                costs=BacktestCosts(),
                diagnostics=diagnostics,
            )

        self.assertEqual(trades, ())
        self.assertEqual(unresolved, 1)
        self.assertEqual(diagnostics["open_position"], 1)
        self.assertEqual(diagnostics["no_strategy_signal"], 0)

    def test_diagnostics_record_position_exit_separately(self):
        candles = self._small_candles()
        higher_timeframes = self._completed_higher_timeframes()
        diagnostics: Counter[str] = Counter()
        with (
            patch("desk_backtest.SLOW_PERIOD", 1),
            patch("desk_backtest._atr", return_value=0.001),
            patch("desk_backtest.strategy_signal", side_effect=("BUY", "SELL")),
        ):
            trades, unresolved = _simulate_window_trades(
                *higher_timeframes,
                candles,
                start_index=2,
                end_index=5,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=1,
                costs=BacktestCosts(),
                diagnostics=diagnostics,
            )

        self.assertEqual(len(trades), 1)
        self.assertEqual(unresolved, 0)
        self.assertEqual(diagnostics["position_exit"], 1)
        self.assertEqual(diagnostics["open_position"], 0)

    def test_validation_retains_holdout_boundary_and_trade_prices(self):
        candles = tuple(
            Candle(
                timestamp=index * 300,
                open=1.1,
                high=1.101,
                low=1.099,
                close=1.1,
                spread_points=10,
            )
            for index in range(200)
        )
        trade = BacktestTrade(
            "BUY",
            candles[186].timestamp,
            candles[190].timestamp,
            1.5,
            "target",
            1.1,
            1.102,
            0.001,
        )
        empty_metrics = BacktestMetrics(
            0, 0, 0, 0, 0, 0, 0, 0, 0, None, None
        )

        simulation_calls = 0

        def simulated_window(*_args, **kwargs):
            nonlocal simulation_calls
            diagnostics = kwargs["diagnostics"]
            if simulation_calls == 0:
                diagnostics.update(no_strategy_signal=2, open_position=1)
            else:
                diagnostics.update(invalid_atr=3, position_exit=1)
            simulation_calls += 1
            return (trade,), 0

        with (
            patch("desk_backtest._validate_candles"),
            patch("desk_backtest._simulate_window", return_value=empty_metrics),
            patch(
                "desk_backtest._simulate_window_trades",
                side_effect=simulated_window,
            ),
        ):
            report = run_strategy_validation(
                "EURUSD",
                candles,
                candles,
                candles,
                candles,
                candles,
                candles,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=2,
                costs=BacktestCosts(),
            )

        self.assertEqual(report.holdout_start_index, 185)
        self.assertEqual(report.holdout_trades, (trade,))
        self.assertEqual(report.holdout_trades[0].entry_price, 1.1)
        self.assertEqual(report.holdout_trades[0].exit_price, 1.102)
        self.assertEqual(report.train_diagnostics.no_strategy_signal, 2)
        self.assertEqual(report.train_diagnostics.open_position, 1)
        self.assertEqual(report.holdout_diagnostics.invalid_atr, 3)
        self.assertEqual(report.holdout_diagnostics.position_exit, 1)
        self.assertEqual(report.diagnostics.no_strategy_signal, 2)
        self.assertEqual(report.diagnostics.invalid_atr, 3)

    def test_validation_uses_real_simulation_and_aggregates_every_diagnostic(self):
        timeframes = self._validation_timeframes()

        def controlled_signal(
            _strategy_id,
            _daily_bias,
            _h4_bias,
            _h1_bias,
            _m30_bias,
            _m15_bias,
            _m5,
            index,
            **_kwargs,
        ):
            if index in (5, 25):
                return "BUY"
            if index == 26:
                return "SELL"
            return None

        with (
            patch("desk_backtest.SLOW_PERIOD", 1),
            patch("desk_backtest._atr", return_value=0.001),
            patch("desk_backtest.strategy_signal", side_effect=controlled_signal),
        ):
            report = run_strategy_validation(
                "EURUSD",
                *timeframes,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=2,
                costs=BacktestCosts(),
            )

        # The train window evaluates 19 bars: the first opens a position and
        # the remaining 18 are held-position bars. Derive the latter instead
        # of keeping an unexplained fixture-specific count.
        self.assertEqual(report.train_diagnostics.evaluated_bars, 19)
        self.assertEqual(
            report.train_diagnostics.open_position,
            report.train_diagnostics.evaluated_bars - 1,
        )
        self.assertEqual(report.holdout_diagnostics.position_exit, 1)
        self.assertEqual(report.holdout_diagnostics.no_strategy_signal, 1)
        for diagnostics in (
            report.train_diagnostics,
            report.holdout_diagnostics,
            report.diagnostics,
        ):
            self.assertEqual(
                diagnostics.evaluated_bars,
                diagnostics.incomplete_timeframes
                + diagnostics.position_exit
                + diagnostics.open_position
                + diagnostics.no_strategy_signal
                + diagnostics.usable_signals,
            )
            self.assertEqual(
                diagnostics.usable_signals,
                diagnostics.invalid_atr
                + diagnostics.rejected_spread
                + diagnostics.opened_positions,
            )
        for diagnostic_field in fields(BacktestDiagnostics):
            name = diagnostic_field.name
            self.assertEqual(
                getattr(report.diagnostics, name),
                getattr(report.train_diagnostics, name)
                + getattr(report.holdout_diagnostics, name),
                name,
            )

    def test_simulation_is_invariant_to_future_m5_bars(self):
        def series(period, start, closes):
            return tuple(
                Candle(
                    timestamp=start + index * period,
                    open=close,
                    high=close + 0.0001,
                    low=close - 0.0001,
                    close=close,
                    spread_points=10,
                )
                for index, close in enumerate(closes)
            )

        higher_closes = tuple(1.0 + index * 0.001 for index in range(60))
        higher_timeframes = tuple(
            series(period, 0, higher_closes)
            for period in (86_400, 14_400, 3_600, 1_800, 900)
        )
        m5_start = len(higher_closes) * 86_400
        m5_prefix = series(300, m5_start, (1.0,) * 29 + (1.01, 1.01))
        m5_with_future = m5_prefix + series(
            300,
            m5_start + len(m5_prefix) * 300,
            (0.1, 9.0, 0.1),
        )

        def simulate(m5):
            diagnostics: Counter[str] = Counter()
            result = _simulate_window_trades(
                *higher_timeframes,
                m5,
                start_index=29,
                end_index=len(m5_prefix),
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=2,
                costs=BacktestCosts(),
                diagnostics=diagnostics,
            )
            return result, diagnostics

        truncated_result, truncated_diagnostics = simulate(m5_prefix)
        full_result, full_diagnostics = simulate(m5_with_future)

        self.assertEqual(full_result, truncated_result)
        self.assertEqual(full_diagnostics, truncated_diagnostics)
        self.assertEqual(full_diagnostics["usable_signals"], 1)
        self.assertEqual(full_diagnostics["opened_positions"], 1)

    def test_setup_journal_links_actual_trade_and_open_position_skip(self):
        base = self._small_candles()
        candles = list(base) + [
            Candle(
                timestamp=index * 300,
                open=1.0,
                high=1.0001,
                low=0.9999,
                close=1.0,
                spread_points=10,
            )
            for index in range(6, 8)
        ]
        candles[4] = Candle(
            timestamp=1_200,
            open=1.0,
            high=1.003,
            low=0.9999,
            close=1.002,
            spread_points=10,
        )
        journal: list[BacktestSetup] = []
        with (
            patch("desk_backtest.SLOW_PERIOD", 1),
            patch("desk_backtest._atr", return_value=0.001),
            patch(
                "desk_backtest.strategy_signal",
                side_effect=("BUY", "BUY", None, None, None),
            ),
        ):
            trades, unresolved = _simulate_window_trades(
                *self._completed_higher_timeframes(),
                tuple(candles),
                start_index=2,
                end_index=7,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=1,
                costs=BacktestCosts(),
                setup_journal=journal,
                symbol="EURUSD",
                split_name="holdout",
            )

        self.assertEqual(unresolved, 0)
        self.assertEqual(len(trades), 1)
        self.assertEqual(len(journal), 2)
        taken, skipped = journal
        self.assertEqual(taken.status, "taken")
        self.assertEqual(taken.outcome_kind, "actual")
        self.assertEqual(trades[0].setup_id, taken.setup_id)
        self.assertEqual(skipped.status, "skipped")
        self.assertEqual(skipped.skip_reason, "position_already_open")
        self.assertEqual(skipped.outcome_kind, "hypothetical")
        self.assertEqual(skipped.exit_reason, "target")
        self.assertIsNotNone(skipped.net_r)
        self.assertEqual(skipped.signal_spread_points, 10)
        self.assertEqual(skipped.entry_spread_points, 10)
        self.assertEqual(skipped.entry_price, 1.00011)

    def test_setup_journal_records_spread_rejection_but_not_no_signal_bars(self):
        higher_timeframes = self._completed_higher_timeframes()
        candles = list(self._small_candles())
        candles[2] = Candle(
            timestamp=candles[2].timestamp,
            open=candles[2].open,
            high=candles[2].high,
            low=candles[2].low,
            close=candles[2].close,
            spread_points=100,
        )
        rejected: list[BacktestSetup] = []
        with (
            patch("desk_backtest.SLOW_PERIOD", 1),
            patch("desk_backtest._atr", return_value=0.001),
            patch("desk_backtest.strategy_signal", side_effect=("BUY", None)),
        ):
            _simulate_window_trades(
                *higher_timeframes,
                tuple(candles),
                start_index=2,
                end_index=5,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=1,
                costs=BacktestCosts(),
                setup_journal=rejected,
                symbol="EURUSD",
                split_name="train",
            )

        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].status, "skipped")
        self.assertEqual(rejected[0].skip_reason, "spread_missing_or_over_limit")

        no_signal: list[BacktestSetup] = []
        with (
            patch("desk_backtest.SLOW_PERIOD", 1),
            patch("desk_backtest.strategy_signal", side_effect=(None, None)),
        ):
            _simulate_window_trades(
                *higher_timeframes,
                self._small_candles(),
                start_index=2,
                end_index=5,
                point=0.00001,
                tick_size=0.00001,
                tick_value=1,
                reward_risk=1,
                costs=BacktestCosts(),
                setup_journal=no_signal,
                symbol="EURUSD",
                split_name="train",
            )
        self.assertEqual(no_signal, [])

    def test_diagnostic_output_names_the_period_and_new_reason_codes(self):
        output = fmt_diagnostics(
            "holdout",
            BacktestDiagnostics(
                evaluated_bars=10,
                incomplete_timeframes=1,
                open_position=2,
                position_exit=3,
                no_strategy_signal=4,
                usable_signals=5,
                invalid_atr=6,
                rejected_spread=7,
                opened_positions=8,
            ),
        )
        self.assertIn("holdout diagnostics", output)
        self.assertIn("open-position=2", output)
        self.assertIn("position-exits=3", output)


if __name__ == "__main__":
    unittest.main()
