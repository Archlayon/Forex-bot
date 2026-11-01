import unittest

from desk_learning import TradeTick, analyze_trade_path


class TradePathAnalysisTests(unittest.TestCase):
    def test_buy_path_reports_extremes_and_hypothetical_exits(self):
        metrics = analyze_trade_path(
            side="BUY",
            entry_price=100,
            stop_distance=10,
            opened_at_msc=100_000,
            closed_at_msc=103_000,
            ticks=(
                TradeTick(100_000, 100, 100.1),
                TradeTick(101_000, 110, 110.1),
                TradeTick(102_000, 105, 105.1),
                TradeTick(103_000, 99, 99.1),
            ),
        )

        self.assertEqual(metrics.status, "COMPLETE")
        self.assertEqual(metrics.mfe_r, 1)
        self.assertEqual(metrics.mae_r, 0.1)
        self.assertEqual(metrics.mfe_time_seconds, 1)
        self.assertEqual(metrics.mae_time_seconds, 3)
        self.assertEqual(metrics.alternatives[0].gross_r, 1)
        self.assertEqual(metrics.alternatives[1].gross_r, 0)

    def test_sell_path_uses_ask_to_measure_liquidation(self):
        metrics = analyze_trade_path(
            side="SELL",
            entry_price=100,
            stop_distance=10,
            opened_at_msc=200_000,
            closed_at_msc=202_000,
            ticks=(
                TradeTick(200_000, 99.9, 100),
                TradeTick(201_000, 89.9, 90),
                TradeTick(202_000, 94.9, 95),
            ),
        )

        self.assertEqual(metrics.status, "COMPLETE")
        self.assertEqual(metrics.mfe_r, 1)
        self.assertEqual(metrics.mae_r, 0)
        self.assertEqual(metrics.alternatives[1].gross_r, 0.5)

    def test_incomplete_coverage_never_reports_alternative_exits(self):
        metrics = analyze_trade_path(
            side="BUY",
            entry_price=100,
            stop_distance=10,
            opened_at_msc=300_000,
            closed_at_msc=1_000_000,
            ticks=(
                TradeTick(300_000, 100, 100.1),
                TradeTick(600_000, 110, 110.1),
            ),
        )

        self.assertEqual(metrics.status, "PARTIAL")
        self.assertEqual(metrics.alternatives, ())

    def test_internal_tick_gap_prevents_counterfactual_estimates(self):
        metrics = analyze_trade_path(
            side="SELL",
            entry_price=100,
            stop_distance=10,
            opened_at_msc=300_000,
            closed_at_msc=900_000,
            ticks=(
                TradeTick(300_000, 100, 100.1),
                TradeTick(600_001, 90, 90.1),
                TradeTick(900_000, 95, 95.1),
            ),
        )

        self.assertEqual(metrics.status, "PARTIAL")
        self.assertEqual(metrics.alternatives, ())

    def test_missing_ticks_are_unavailable(self):
        metrics = analyze_trade_path(
            side="BUY",
            entry_price=100,
            stop_distance=10,
            opened_at_msc=400_000,
            closed_at_msc=401_000,
            ticks=(),
        )

        self.assertEqual(metrics.status, "UNAVAILABLE")
        self.assertIsNone(metrics.mfe_r)

    def test_invalid_side_and_risk_parameters_are_rejected(self):
        arguments = {
            "entry_price": 100,
            "stop_distance": 10,
            "opened_at_msc": 500_000,
            "closed_at_msc": 500_000,
            "ticks": (),
        }
        with self.assertRaises(ValueError):
            analyze_trade_path(side="LONG", **arguments)
        with self.assertRaises(ValueError):
            analyze_trade_path(
                side="BUY",
                **{**arguments, "stop_distance": 0},
            )


if __name__ == "__main__":
    unittest.main()
