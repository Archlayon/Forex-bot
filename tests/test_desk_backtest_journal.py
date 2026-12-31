import csv
import math
import unittest
from datetime import datetime, timezone
from io import StringIO
from unittest.mock import patch

from desk_agents import Candle
from desk_backtest import (
    BacktestMetrics,
    BacktestReport,
    _journal_market_type,
    format_validation_report,
)
from desk_backtest_journal import (
    BacktestSetup,
    format_setup_journal_report,
    serialize_setup_journal_csv,
    summarize_setup_journal,
)


class BacktestJournalTests(unittest.TestCase):
    @staticmethod
    def _row(
        setup_id: str,
        *,
        split: str = "holdout",
        market_type: str = "trend",
        status: str = "taken",
        outcome_kind: str = "actual",
        net_r: float | None = 0.0,
        skip_reason: str | None = None,
        exit_reason: str | None = "target",
        symbol: str = "EURUSD",
        strategy_id: str = "trend_pullback",
        signal_time: int = 1_700_000_000,
    ) -> BacktestSetup:
        return BacktestSetup(
            setup_id=setup_id,
            symbol=symbol,
            strategy_id=strategy_id,
            split=split,
            signal_time=signal_time,
            entry_time=signal_time + 300,
            side="BUY",
            status=status,
            skip_reason=skip_reason,
            market_type=market_type,
            range_size_points=20.0,
            signal_spread_points=1.5,
            entry_spread_points=2.0,
            h1_atr=0.001,
            volatility_ratio=1.2,
            entry_price=1.1,
            stop_distance=0.0005,
            outcome_kind=outcome_kind,
            exit_time=signal_time + 600 if net_r is not None else None,
            exit_reason=exit_reason if net_r is not None else None,
            net_r=net_r,
            net_points=net_r * 50.0 if net_r is not None else None,
            net_pips=net_r * 5.0 if net_r is not None else None,
        )

    def test_actual_and_skipped_results_stay_separate_by_split(self):
        rows = (
            self._row("actual-win", net_r=1.0, signal_time=1_700_000_000),
            self._row("actual-loss", net_r=-0.5, signal_time=1_700_000_300),
            self._row(
                "skipped-counterfactual",
                status="skipped",
                outcome_kind="hypothetical",
                skip_reason="position_already_open",
                net_r=0.75,
                signal_time=1_700_000_600,
            ),
            self._row(
                "train-win",
                split="train",
                market_type="range",
                net_r=1.0,
            ),
        )

        summaries = summarize_setup_journal(rows)
        by_split_market = {(item.split, item.market_type): item for item in summaries}
        holdout = by_split_market[("holdout", "trend")]
        train = by_split_market[("train", "range")]

        self.assertEqual(holdout.setup_count, 3)
        self.assertEqual(holdout.taken_count, 2)
        self.assertEqual(holdout.skipped_count, 1)
        self.assertEqual(holdout.actual_closed_count, 2)
        self.assertEqual(holdout.actual_wins, 1)
        self.assertEqual(holdout.win_rate_percent, 50.0)
        self.assertAlmostEqual(holdout.expectancy_r, 0.25)
        self.assertAlmostEqual(holdout.profit_factor, 2.0)
        self.assertAlmostEqual(holdout.max_drawdown_r, 0.5)
        self.assertEqual(holdout.skipped_hypothetical_count, 1)
        self.assertAlmostEqual(holdout.skipped_hypothetical_net_r, 0.75)
        self.assertAlmostEqual(holdout.skipped_hypothetical_expectancy_r, 0.75)
        self.assertEqual(train.actual_closed_count, 1)
        self.assertEqual(train.skipped_hypothetical_count, 0)

    def test_profit_factor_edge_cases_are_explicit(self):
        all_win = summarize_setup_journal((self._row("win", net_r=1.0),))[0]
        flat = summarize_setup_journal((self._row("flat", net_r=0.0),))[0]
        self.assertTrue(math.isinf(all_win.profit_factor))
        self.assertEqual(flat.profit_factor, 0.0)
        self.assertEqual(flat.win_rate_percent, 0.0)

    def test_csv_is_escaped_and_contains_utc_and_setup_outcome_fields(self):
        row = self._row(
            "csv-row",
            status="skipped",
            outcome_kind="hypothetical",
            skip_reason="position, already open",
            exit_reason='opposite, "signal"',
            net_r=-0.25,
            signal_time=1,
        )
        output = serialize_setup_journal_csv((row,))
        parsed = list(csv.DictReader(StringIO(output)))

        self.assertEqual(len(parsed), 1)
        record = parsed[0]
        self.assertEqual(record["schema_version"], "1")
        self.assertEqual(record["setup_id"], "csv-row")
        self.assertEqual(record["skip_reason"], "position, already open")
        self.assertEqual(record["exit_reason"], 'opposite, "signal"')
        self.assertEqual(record["outcome_kind"], "hypothetical")
        self.assertEqual(
            record["signal_time_utc"],
            datetime.fromtimestamp(1, tz=timezone.utc).isoformat(timespec="seconds"),
        )
        self.assertEqual(record["net_r"], "-0.25")

    def test_market_type_uses_bias_direction_and_marks_unknown_data(self):
        h1 = tuple(
            Candle(index * 3_600, 1.0, 1.0001, 0.9999, 1.0, 10)
            for index in range(6)
        )
        m5 = (Candle(0, 1.0, 1.0001, 0.9999, 1.0, 10),)

        trend = _journal_market_type(
            ("UP", "UP", "UP", "DOWN", None),
            "BUY",
            h1,
            0,
            0.001,
            m5,
            0,
            0.00001,
        )
        range_market = _journal_market_type(
            ("UP", "DOWN", "DOWN", "UP", None),
            "BUY",
            h1,
            0,
            0.001,
            m5,
            0,
            0.00001,
        )
        unknown = _journal_market_type(
            (None, None, None, None, None),
            "BUY",
            h1,
            0,
            0.001,
            m5,
            0,
            0.00001,
        )
        with patch("desk_backtest._atr", return_value=0.001):
            volatile = _journal_market_type(
                ("DOWN",) * 5,
                "BUY",
                h1,
                5,
                0.002,
                m5,
                0,
                0.00001,
            )

        self.assertEqual(trend[0], "trend")
        self.assertEqual(range_market[0], "range")
        self.assertEqual(unknown[0], "unknown")
        self.assertEqual(volatile[0], "volatile")
        self.assertAlmostEqual(volatile[1], 2.0)

    def test_validation_report_includes_setup_performance_breakdown(self):
        metrics = BacktestMetrics(
            trades=0,
            wins=0,
            losses=0,
            win_rate_percent=0.0,
            net_r=0.0,
            expectancy_r=0.0,
            profit_factor=0.0,
            max_drawdown_r=0.0,
            unresolved_at_end=0,
            start_time=None,
            end_time=None,
        )
        row = self._row("report-row", net_r=0.5)
        report = BacktestReport(
            symbol="EURUSD",
            bars=1,
            train=metrics,
            holdout=metrics,
            walk_forward_folds=(),
            cost_summary="costs applied",
            warning="historical only",
            setup_journal=(row,),
        )
        expected = format_setup_journal_report((row,))
        self.assertIn(expected, format_validation_report(report))

    def test_empty_report_says_no_setups_were_recorded(self):
        self.assertIn("no strategy setups", format_setup_journal_report(()))


if __name__ == "__main__":
    unittest.main()
