import unittest

from desk_agents import Candle, PairResearchAgent
from desk_strategy import (
    atr,
    atr_at,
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
        candles = tuple(
            Candle(index, close, close + 0.3, close - 0.3, close)
            for index, close in enumerate(closes)
        )
        report = PairResearchAgent().analyze(
            "EURUSD",
            candles,
            daily_candles=candles,
            h4_candles=candles,
            m30_candles=candles,
            m15_candles=candles,
            m5_candles=candles,
        )
        self.assertEqual(report.signal, "BUY")


if __name__ == "__main__":
    unittest.main()
