import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from research_engine import (
    BacktestConfig,
    Bar,
    DataValidationError,
    ResearchSession,
    StrategyConfig,
    chronological_split,
    load_csv,
    run_backtest,
    validate_bars,
)

BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)


def bar(i, o, h, low, c, spread=0.0):
    return Bar(BASE + timedelta(hours=i), o, h, low, c, spread)


class ValidationTests(unittest.TestCase):
    def test_rejects_naive_duplicate_nonmonotonic_and_invalid_ohlc(self):
        with self.assertRaises(DataValidationError):
            validate_bars([Bar(datetime(2025, 1, 1), 1, 1, 1, 1, 0)])
        with self.assertRaises(DataValidationError):
            validate_bars([bar(0, 1, 1, 1, 1), bar(0, 1, 1, 1, 1)])
        with self.assertRaises(DataValidationError):
            validate_bars([bar(1, 1, 1, 1, 1), bar(0, 1, 1, 1, 1)])
        with self.assertRaises(DataValidationError):
            validate_bars([bar(0, 1, 0.9, 1, 1)])
        with self.assertRaises(DataValidationError):
            validate_bars([bar(0, 1, math.inf, 1, 1)])
        with self.assertRaises(DataValidationError):
            validate_bars([bar(0, 1, 1, 1, 1, -0.1)])

    def test_rejects_non_numeric_inputs_and_invalid_config_types(self):
        with self.assertRaises(DataValidationError):
            validate_bars([Bar(BASE, "1.0", 1, 1, 1, 0)])
        with self.assertRaises(DataValidationError):
            validate_bars([Bar(BASE, 1, 1, 1, 1, True)])
        with self.assertRaises(ValueError):
            BacktestConfig(quantity=True)
        with self.assertRaises(ValueError):
            BacktestConfig(fixed_spread="0.1")
        with self.assertRaises(ValueError):
            StrategyConfig(1, 2, "yes")

    def test_csv_requires_timezone_and_explicit_spread(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "prices.csv"
            path.write_text(
                "timestamp,open,high,low,close\n2025-01-01T00:00:00,1,1,1,1\n",
                encoding="utf-8",
            )
            with self.assertRaises(DataValidationError):
                load_csv(path)
            with self.assertRaises(DataValidationError):
                load_csv(path, fixed_spread=0.001)
            with self.assertRaises(DataValidationError):
                load_csv(path, fixed_spread="0.001")
            path.write_text(
                "timestamp,open,high,low,close\n2025-01-01T00:00:00Z,1,1,1,1\n",
                encoding="utf-8",
            )
            loaded = load_csv(path, fixed_spread=0.001)
            self.assertAlmostEqual(loaded[0].spread, 0.001)

    def test_unspecified_spread_fails_closed(self):
        with self.assertRaises(DataValidationError):
            run_backtest([Bar(BASE, 1, 1, 1, 1)])
        result = run_backtest(
            [Bar(BASE, 1, 1, 1, 1)], config=BacktestConfig(fixed_spread=0.0)
        )
        self.assertEqual(result.bars_tested, 1)


class SimulationTests(unittest.TestCase):
    def test_signal_enters_only_next_bar_open(self):
        bars = [
            bar(0, 10, 10, 10, 10),
            bar(1, 10, 10, 10, 10),
            bar(2, 20, 20, 20, 20),
            bar(3, 21, 21, 21, 21),
            bar(4, 22, 22, 22, 22),
        ]
        result = run_backtest(bars, StrategyConfig(1, 2), BacktestConfig())
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].entry_time, bars[3].timestamp)
        self.assertEqual(result.trades[0].entry_price, bars[3].open)
        self.assertEqual(result.trades[0].exit_reason, "end_of_data")

    def test_prior_bars_warm_indicators_without_scoring_or_trading_them(self):
        prior = [bar(0, 10, 10, 10, 10), bar(1, 20, 20, 20, 20)]
        scored = [bar(2, 20, 21, 20, 21), bar(3, 21, 21, 21, 21)]
        strategy = StrategyConfig(1, 2)

        cold = run_backtest(scored, strategy)
        warmed = run_backtest(scored, strategy, prior_bars=prior)

        self.assertEqual(cold.trades, ())
        self.assertEqual(warmed.bars_tested, len(scored))
        self.assertEqual(
            [p.timestamp for p in warmed.equity_curve], [b.timestamp for b in scored]
        )
        self.assertEqual(len(warmed.trades), 1)
        self.assertEqual(warmed.trades[0].entry_time, scored[0].timestamp)
        self.assertEqual(warmed.trades[0].exit_time, scored[-1].timestamp)
        self.assertEqual(warmed.trades[0].exit_reason, "end_of_data")

    def test_current_scored_close_cannot_signal_at_its_own_open(self):
        prior = [bar(0, 10, 10, 10, 10), bar(1, 10, 10, 10, 10)]
        scored = [bar(2, 10, 30, 10, 30), bar(3, 30, 30, 30, 30)]
        result = run_backtest(scored, StrategyConfig(1, 2), prior_bars=prior)
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].entry_time, scored[1].timestamp)
        self.assertNotEqual(result.trades[0].entry_time, scored[0].timestamp)

    def test_prior_bars_must_be_valid_and_non_overlapping(self):
        scored = [bar(2, 10, 10, 10, 10)]
        with self.assertRaises(DataValidationError):
            run_backtest(scored, prior_bars=[bar(2, 10, 10, 10, 10)])
        with self.assertRaises(DataValidationError):
            run_backtest(scored, prior_bars=[bar(1, 10, 9, 10, 10)])

    def test_spread_slippage_and_commission_are_charged(self):
        bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 11, 11, 11, 11, 0.2),
            bar(2, 11, 11, 11, 11, 0.2),
            bar(3, 11, 11, 11, 11, 0.2),
        ]
        cfg = BacktestConfig(
            initial_equity=100,
            quantity=1,
            slippage=0.05,
            commission_per_unit=1,
            stop_loss=None,
        )
        result = run_backtest(bars, StrategyConfig(1, 2), cfg)
        trade = result.trades[0]
        self.assertAlmostEqual(trade.gross_pnl, -0.3)
        self.assertAlmostEqual(trade.net_pnl, -2.3)
        self.assertAlmostEqual(result.final_equity, 97.7)
        # Intrabar liquidation marks must include the same spread, slippage,
        # and both commissions used by the realized trade accounting.
        self.assertAlmostEqual(result.max_drawdown, 2.3)

    def test_if_stop_and_target_both_touch_stop_wins(self):
        bars = [
            bar(0, 10, 10, 10, 10),
            bar(1, 11, 11, 11, 11),
            bar(2, 10, 12, 8, 10),
            bar(3, 10, 10, 10, 10),
        ]
        cfg = BacktestConfig(initial_equity=100, stop_loss=1, take_profit=1)
        result = run_backtest(bars, StrategyConfig(1, 2), cfg)
        self.assertEqual(result.trades[0].exit_reason, "stop")
        self.assertAlmostEqual(result.trades[0].net_pnl, -1)

    def test_intrabar_drawdown_detects_account_wipe_despite_close_recovery(self):
        bars = [
            bar(0, 10, 10, 10, 10),
            bar(1, 11, 11, 11, 11),
            bar(2, 12, 13, 1, 13),
            bar(3, 13, 13, 13, 13),
        ]
        result = run_backtest(
            bars,
            StrategyConfig(1, 2),
            BacktestConfig(initial_equity=100, quantity=10),
        )

        # Close samples recover to +10, but the executable low marks equity at
        # -10 after a favorable intrabar peak of 110. The assumed high-before-low
        # ordering intentionally gives the conservative $120 peak-to-trough.
        self.assertAlmostEqual(result.equity_curve[2].equity, 110)
        self.assertAlmostEqual(result.final_equity, 110)
        self.assertAlmostEqual(result.max_drawdown, 120)
        self.assertAlmostEqual(result.max_drawdown_fraction, 120 / 110)

    def test_intrabar_stop_drawdown_uses_executable_fill_for_both_sides(self):
        long_bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 11, 11, 11, 11, 0.2),
            bar(2, 11, 11.2, 10.65, 11, 0.2),
            bar(3, 11, 11, 11, 11, 0.2),
        ]
        short_bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 9, 9, 9, 9, 0.2),
            bar(2, 9, 9.3, 8.8, 9, 0.2),
            bar(3, 9, 9, 9, 9, 0.2),
        ]
        long = run_backtest(
            long_bars,
            StrategyConfig(1, 2),
            BacktestConfig(stop_loss=0.5, slippage=0.05),
        )
        short = run_backtest(
            short_bars,
            StrategyConfig(1, 2, True),
            BacktestConfig(stop_loss=0.5, slippage=0.05),
        )

        # The raw OHLC extremes are beyond the stop. Drawdown must use the
        # modeled bid/ask stop fill plus slippage, not the post-stop extreme.
        self.assertAlmostEqual(long.max_drawdown, 0.55)
        self.assertAlmostEqual(short.max_drawdown, 0.55)
        self.assertEqual(long.trades[0].exit_reason, "stop")
        self.assertEqual(short.trades[0].exit_reason, "stop")

    def test_open_gap_exit_does_not_use_later_bar_extremes_for_drawdown(self):
        bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 11, 11, 11, 11, 0.2),
            bar(2, 11, 11.2, 10.9, 11.1, 0.2),
            # The stop is crossed at the open; later high/low belong to a
            # period when this position has already been exited.
            bar(3, 9.5, 13, 1, 9.6, 0.2),
        ]
        result = run_backtest(
            bars, StrategyConfig(1, 2), BacktestConfig(stop_loss=0.5, slippage=0.05)
        )

        self.assertAlmostEqual(result.trades[0].exit_price, 9.35)
        self.assertAlmostEqual(result.max_drawdown, 1.8)

    def test_long_stop_triggers_and_fills_on_bid_not_mid(self):
        bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 11, 11, 11, 11, 0.2),
            bar(2, 11, 11.2, 10.65, 11, 0.2),
            bar(3, 11, 11, 11, 11, 0.2),
        ]
        result = run_backtest(
            bars, StrategyConfig(1, 2), BacktestConfig(stop_loss=0.5, slippage=0.05)
        )
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "stop")
        self.assertAlmostEqual(trade.entry_price, 11.15)
        self.assertAlmostEqual(trade.exit_price, 10.6)
        self.assertAlmostEqual(trade.gross_pnl, -0.55)

    def test_short_stop_triggers_and_fills_on_ask_not_mid(self):
        bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 9, 9, 9, 9, 0.2),
            bar(2, 9, 9.3, 8.8, 9, 0.2),
            bar(3, 9, 9, 9, 9, 0.2),
        ]
        result = run_backtest(
            bars,
            StrategyConfig(1, 2, True),
            BacktestConfig(stop_loss=0.5, slippage=0.05),
        )
        trade = result.trades[0]
        self.assertEqual(trade.side, "short")
        self.assertEqual(trade.exit_reason, "stop")
        self.assertAlmostEqual(trade.entry_price, 8.85)
        self.assertAlmostEqual(trade.exit_price, 9.4)
        self.assertAlmostEqual(trade.gross_pnl, -0.55)

    def test_long_stop_gap_fills_at_worse_open_bid(self):
        bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 11, 11, 11, 11, 0.2),
            bar(2, 11, 11.2, 10.9, 11.1, 0.2),
            bar(3, 9.5, 9.7, 9.4, 9.6, 0.2),
        ]
        result = run_backtest(
            bars, StrategyConfig(1, 2), BacktestConfig(stop_loss=0.5, slippage=0.05)
        )
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "stop")
        self.assertAlmostEqual(trade.exit_price, 9.35)  # opening bid 9.4 less slippage

    def test_short_stop_gap_fills_at_worse_open_ask(self):
        bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 9, 9, 9, 9, 0.2),
            bar(2, 9, 9.1, 8.8, 8.9, 0.2),
            bar(3, 10, 10.2, 9.9, 10.1, 0.2),
        ]
        result = run_backtest(
            bars,
            StrategyConfig(1, 2, True),
            BacktestConfig(stop_loss=0.5, slippage=0.05),
        )
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "stop")
        self.assertAlmostEqual(
            trade.exit_price, 10.15
        )  # opening ask 10.1 plus slippage

    def test_target_uses_executable_quote_and_gap_improvement(self):
        bars = [
            bar(0, 10, 10, 10, 10, 0.2),
            bar(1, 11, 11, 11, 11, 0.2),
            bar(2, 11, 11.2, 10.9, 11.2, 0.2),
            bar(3, 12.2, 12.3, 12.1, 12.2, 0.2),
        ]
        result = run_backtest(
            bars, StrategyConfig(1, 2), BacktestConfig(take_profit=0.5, slippage=0.1)
        )
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "take_profit")
        self.assertAlmostEqual(
            trade.exit_price, 12.1
        )  # opening bid, improved limit fill; no adverse slippage

    def test_invalid_assumed_fill_fails_closed(self):
        bars = [bar(0, 10, 10, 10, 10), bar(1, 11, 11, 11, 11), bar(2, 11, 11, 11, 11)]
        with self.assertRaises(DataValidationError):
            run_backtest(bars, StrategyConfig(1, 2), BacktestConfig(slippage=100))
        with self.assertRaises(DataValidationError):
            run_backtest(bars, StrategyConfig(1, 2), BacktestConfig(stop_loss=100))

    def test_stopped_position_does_not_reenter_on_unchanged_signal(self):
        bars = [
            bar(0, 10, 10, 10, 10),
            bar(1, 11, 11, 11, 11),
            bar(2, 11, 12, 9, 12),
            bar(3, 12, 13, 12, 13),
            bar(4, 13, 14, 13, 14),
        ]
        result = run_backtest(bars, StrategyConfig(1, 2), BacktestConfig(stop_loss=0.5))
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason, "stop")

    def test_equity_curve_and_drawdown(self):
        bars = [
            bar(0, 10, 10, 10, 10),
            bar(1, 11, 11, 11, 11),
            bar(2, 11, 11, 11, 11),
            bar(3, 9, 9, 9, 9),
        ]
        result = run_backtest(
            bars, StrategyConfig(1, 2), BacktestConfig(initial_equity=100)
        )
        self.assertEqual(len(result.equity_curve), len(bars))
        self.assertGreaterEqual(result.max_drawdown, 0)
        self.assertGreaterEqual(result.max_drawdown_fraction, 0)

    def test_short_is_optional_and_supported(self):
        bars = [
            bar(0, 10, 10, 10, 10),
            bar(1, 9, 9, 9, 9),
            bar(2, 8, 8, 8, 8),
            bar(3, 7, 7, 7, 7),
        ]
        no_short = run_backtest(bars, StrategyConfig(1, 2, False))
        with_short = run_backtest(bars, StrategyConfig(1, 2, True))
        self.assertEqual(len(no_short.trades), 0)
        self.assertEqual(with_short.trades[0].side, "short")

    def test_splits_are_ordered_and_holdout_runs_once_per_session(self):
        bars = [bar(i, 10 + i, 10 + i, 10 + i, 10 + i) for i in range(10)]
        split = chronological_split(bars)
        self.assertEqual(split.train + split.validation + split.holdout, tuple(bars))
        session = ResearchSession(bars)
        strategy = StrategyConfig(1, 2)
        with self.assertWarns(DeprecationWarning):
            session.run_development(strategy)
        session.evaluate_holdout_once(strategy)
        with self.assertRaises(RuntimeError):
            session.evaluate_holdout_once(strategy)

    def test_legacy_development_wrapper_preserves_pooled_contract(self):
        bars = [bar(i, 10 + i, 10 + i, 10 + i, 10 + i) for i in range(10)]
        session = ResearchSession(bars)
        strategy = StrategyConfig(1, 2)

        with self.assertWarns(DeprecationWarning):
            actual = session.run_development(strategy)

        expected = run_backtest(
            session.splits.train + session.splits.validation, strategy
        )
        self.assertEqual(actual, expected)
        self.assertEqual(
            actual.bars_tested,
            len(session.splits.train) + len(session.splits.validation),
        )

    def test_development_segments_score_independently_with_causal_warmup(self):
        bars = [bar(i, 10 + i, 10 + i, 10 + i, 10 + i) for i in range(10)]
        session = ResearchSession(bars)
        strategy = StrategyConfig(1, 2)

        training, validation = session.run_development_segments(strategy)

        self.assertEqual(training, run_backtest(session.splits.train, strategy))
        self.assertEqual(
            validation,
            run_backtest(
                session.splits.validation, strategy, prior_bars=session.splits.train
            ),
        )
        self.assertEqual(training.bars_tested, len(session.splits.train))
        self.assertEqual(validation.bars_tested, len(session.splits.validation))
        self.assertEqual(
            [point.timestamp for point in validation.equity_curve],
            [b.timestamp for b in session.splits.validation],
        )
        # Warmup can inform the first validation open without carrying a position.
        self.assertEqual(
            validation.trades[0].entry_time, session.splits.validation[0].timestamp
        )

    def test_legacy_holdout_is_cold_start_and_guard_is_instance_local(self):
        bars = [bar(i, 10 + i, 10 + i, 10 + i, 10 + i) for i in range(10)]
        strategy = StrategyConfig(1, 2)
        session = ResearchSession(bars)
        with self.assertWarns(DeprecationWarning):
            holdout = session.evaluate_holdout_once(strategy)

        # With the same prior training+validation history, the first holdout
        # bar can act on a warmed signal; the compatibility API cold-starts.
        warmed = run_backtest(
            session.splits.holdout,
            strategy,
            prior_bars=session.splits.train + session.splits.validation,
        )
        self.assertEqual(holdout.trades, ())
        self.assertEqual(len(warmed.trades), 1)
        self.assertEqual(
            warmed.trades[0].entry_time, session.splits.holdout[0].timestamp
        )

        # A new object has a fresh in-memory flag; no cross-session protection.
        second_session = ResearchSession(bars)
        with self.assertWarns(DeprecationWarning):
            second_holdout = second_session.evaluate_holdout_once(strategy)
        self.assertEqual(second_holdout, holdout)

    def test_warmed_holdout_uses_only_prior_development_and_consumes_guard(self):
        bars = [bar(i, 10 + i, 10 + i, 10 + i, 10 + i) for i in range(10)]
        strategy = StrategyConfig(1, 2)
        session = ResearchSession(bars)

        actual = session.evaluate_holdout_once_warmed(strategy)
        expected = run_backtest(
            session.splits.holdout,
            strategy,
            prior_bars=session.splits.train + session.splits.validation,
        )
        self.assertEqual(actual, expected)
        self.assertEqual(actual.bars_tested, len(session.splits.holdout))
        self.assertEqual(
            [point.timestamp for point in actual.equity_curve],
            [b.timestamp for b in session.splits.holdout],
        )
        self.assertEqual(
            actual.trades[0].entry_time, session.splits.holdout[0].timestamp
        )
        with self.assertWarns(DeprecationWarning):
            with self.assertRaises(RuntimeError):
                session.evaluate_holdout_once(strategy)

    def test_bad_strategy_and_split_sizes_rejected(self):
        with self.assertRaises(ValueError):
            StrategyConfig(3, 2)
        with self.assertRaises(ValueError):
            chronological_split([bar(0, 1, 1, 1, 1)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
