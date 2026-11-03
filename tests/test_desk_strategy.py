import unittest

from desk_agents import Candle, PairResearchAgent
from desk_strategy import (
    BAR_SECONDS,
    atr,
    atr_at,
    completed_bar_problem,
    crossover_direction,
    multi_timeframe_signal,
    sma,
    sma_at,
    trend_direction,
)


class SharedStrategyTests(unittest.TestCase):
    def test_live_and_backtest_share_trend_and_crossover_indicators(self):
        values = [100.0] * 45 + [101.0]
        self.assertEqual(trend_direction(values, len(values) - 1), "UP")
        self.assertEqual(crossover_direction(values, len(values) - 1), "UP")

    def test_shared_multi_timeframe_decision_rejects_mixed_bias(self):
        self.assertEqual(
            multi_timeframe_signal("UP", "UP", "UP", "UP", "UP", "UP"),
            "BUY",
        )
        self.assertEqual(
            multi_timeframe_signal("DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN"),
            "SELL",
        )
        self.assertIsNone(
            multi_timeframe_signal("UP", "DOWN", "UP", "UP", "UP", "UP")
        )
        self.assertIsNone(
            multi_timeframe_signal("UP", "UP", "UP", "UP", "UP", "DOWN")
        )
        self.assertIsNone(
            multi_timeframe_signal("UP", "UP", "DOWN", "DOWN", "UP", "UP")
        )
        self.assertEqual(
            multi_timeframe_signal("UP", "UP", "FLAT", "FLAT", "UP", "UP"),
            "BUY",
        )

    def test_shared_sma_and_atr_preserve_indexed_and_latest_behavior(self):
        candles = tuple(
            Candle(index, 10 + index, 12 + index, 10 + index, 11 + index)
            for index in range(16)
        )
        values = [float(index) for index in range(5)]
        self.assertEqual(sma(values, 3), 3.0)
        self.assertEqual(sma_at(values, 3, 3), 2.0)
        self.assertIsNone(sma_at(values, 1, 3))
        self.assertEqual(atr(candles, 14), 2.0)
        self.assertEqual(atr_at(candles, 14, 14), 2.0)

    def test_live_pair_agent_still_uses_shared_direction_and_crossover(self):
        closes = [100.0] * 45 + [101.0]
        server_now = 1_700_000_000
        # Each timeframe gets candles whose last bar closes at server_now,
        # so all pass the completed-bar check with server time.
        period_by_tf = {"D1": 86_400, "H4": 14_400, "H1": 3_600,
                        "M30": 1_800, "M15": 900, "M5": 300}
        tf_candles = {}
        for name, period in period_by_tf.items():
            tf_candles[name] = tuple(
                Candle(server_now - (len(closes) - i) * period, close, close + 0.3, close - 0.3, close)
                for i, close in enumerate(closes)
            )
        report = PairResearchAgent().analyze(
            "EURUSD",
            tf_candles["M5"],
            daily_candles=tf_candles["D1"],
            h1_candles=tf_candles["H1"],
            h4_candles=tf_candles["H4"],
            m30_candles=tf_candles["M30"],
            m15_candles=tf_candles["M15"],
            m5_candles=tf_candles["M5"],
            server_now=server_now,
        )
        self.assertEqual(report.signal, "BUY")


class CompletedBarFilterTests(unittest.TestCase):
    def _candles(self, *stamps: int) -> tuple[Candle, ...]:
        return tuple(
            Candle(int(stamp), 100.0, 100.5, 99.5, 100.0) for stamp in stamps
        )

    def test_last_bar_closed_passes(self):
        server_now = 1_700_000_000
        # M5 bar closed 10 minutes ago (well within max_age_bars=3)
        candles = self._candles(server_now - 900, server_now - 600)
        self.assertIsNone(
            completed_bar_problem("M5", candles, server_now)
        )

    def test_last_bar_still_forming_waits(self):
        server_now = 1_700_000_000
        # M5 bar started 100 seconds ago; closes in 200 seconds (still forming)
        candles = self._candles(server_now - 700, server_now - 100)
        self.assertEqual(
            completed_bar_problem("M5", candles, server_now),
            "M5: last bar has not closed.",
        )

    def test_future_timestamp_waits(self):
        server_now = 1_700_000_000
        candles = self._candles(server_now - 600, server_now + 1000)
        self.assertEqual(
            completed_bar_problem("M5", candles, server_now),
            "M5: last bar has not closed.",
        )

    def test_duplicate_timestamps_waits(self):
        server_now = 1_700_000_000
        candles = self._candles(server_now - 600, server_now - 600)
        self.assertEqual(
            completed_bar_problem("M5", candles, server_now),
            "M5: duplicate or out-of-order timestamps.",
        )

    def test_out_of_order_timestamps_waits(self):
        server_now = 1_700_000_000
        candles = self._candles(server_now - 600, server_now - 900)
        self.assertEqual(
            completed_bar_problem("M5", candles, server_now),
            "M5: duplicate or out-of-order timestamps.",
        )

    def test_stale_series_waits(self):
        server_now = 1_700_000_000
        # Last bar closed 1500 seconds ago (> max_age_bars=3 * 300 = 900)
        candles = self._candles(server_now - 1800, server_now - 1500)
        self.assertEqual(
            completed_bar_problem("M5", candles, server_now),
            "M5: last completed bar is stale.",
        )

    def test_bar_stamps_3h_ahead_of_local_clock_do_not_misflag(self):
        # Broker server is UTC+3; local time.time() would be 3h behind.
        # The check must use server_now, not local clock, so a bar that
        # closed 10 minutes ago in server time passes even though it would
        # appear "in the future" relative to local time minus 3h.
        server_now = 1_700_000_000
        local_now = server_now - 3 * 60 * 60  # 3h behind server
        # Bar closed 10 minutes ago in server time; local clock sees it as
        # 3h10m in the future, which would wrongly flag "still forming"
        # if we used local time.
        candles = self._candles(server_now - 900, server_now - 600)
        self.assertIsNone(
            completed_bar_problem("M5", candles, server_now),
            "Server-time check must not misflag bars that are closed in "
            f"server time ({local_now=}, {server_now=}).",
        )

    def test_no_candles_waits(self):
        server_now = 1_700_000_000
        self.assertEqual(
            completed_bar_problem("M5", (), server_now),
            "M5: no bars.",
        )

    def test_unknown_timeframe_waits(self):
        server_now = 1_700_000_000
        candles = self._candles(server_now - 600, server_now - 300)
        self.assertEqual(
            completed_bar_problem("M10", candles, server_now),
            "M10: unknown timeframe.",
        )


if __name__ == "__main__":
    unittest.main()
