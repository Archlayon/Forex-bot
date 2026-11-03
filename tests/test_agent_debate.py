import unittest

from agent_debate import debate_signal
from desk_agents import Candle, PairResearchAgent
from desk_strategy import (
    BASELINE_STRATEGY,
    HYBRID_STRATEGY,
    MEAN_REVERSION_STRATEGY,
)


class EntryConsensusTests(unittest.TestCase):
    def test_baseline_requires_sufficient_confluence(self):
        verdict = debate_signal("BUY", 0.54, True, BASELINE_STRATEGY)

        self.assertFalse(verdict.approved)
        self.assertIn("researcher=False", verdict.rationale)

    def test_range_strategy_uses_its_own_signal_rule_not_trend_confluence(self):
        verdict = debate_signal("BUY", 0.0, True, MEAN_REVERSION_STRATEGY)
        hybrid = debate_signal("BUY", 0.0, True, HYBRID_STRATEGY)

        self.assertTrue(verdict.approved)
        self.assertIn("strategy-specific range rule", verdict.rationale)
        self.assertTrue(hybrid.approved)
        self.assertIn("strategy-specific range rule", hybrid.rationale)

    def test_valid_mean_reversion_signal_is_not_blocked_by_flat_confluence(self):
        server_now = 1_700_000_000
        period_by_tf = {"D1": 86_400, "H4": 14_400, "H1": 3_600,
                        "M30": 1_800, "M15": 900, "M5": 300}
        tf_candles = {}
        for name, period in period_by_tf.items():
            tf_candles[name] = tuple(
                Candle(server_now - (60 - i) * period, 1.0, 1.01, 0.99, 1.0)
                for i in range(60)
            )
        closes = [100.0 - index for index in range(45)] + [62.0]
        m5 = tuple(
            Candle(server_now - (46 - i) * 300, close, close + 0.2, close - 0.2, close)
            for i, close in enumerate(closes)
        )
        tf_candles["M5"] = m5
        analysis = PairResearchAgent().analyze(
            "EURUSD",
            tf_candles["M5"],
            daily_candles=tf_candles["D1"],
            h1_candles=tf_candles["H1"],
            h4_candles=tf_candles["H4"],
            m30_candles=tf_candles["M30"],
            m15_candles=tf_candles["M15"],
            m5_candles=tf_candles["M5"],
            strategy_id=MEAN_REVERSION_STRATEGY,
            server_now=server_now,
        )

        self.assertEqual(analysis.signal, "BUY")
        self.assertEqual(analysis.confluence_score, 0.0)
        verdict = debate_signal(
            analysis.signal,
            abs(analysis.confluence_score or 0.0),
            True,
            strategy_id=analysis.strategy_id,
        )
        self.assertTrue(verdict.approved)

    def test_range_strategy_still_requires_signal_and_risk_approval(self):
        no_signal = debate_signal("WAIT", 0.0, True, MEAN_REVERSION_STRATEGY)
        risk_blocked = debate_signal("BUY", 0.0, False, MEAN_REVERSION_STRATEGY)

        self.assertFalse(no_signal.approved)
        self.assertFalse(risk_blocked.approved)

    def test_invalid_confidence_and_unknown_strategy_fail_closed(self):
        invalid_confidence = debate_signal(
            "BUY",
            float("inf"),
            True,
            MEAN_REVERSION_STRATEGY,
        )
        unknown_strategy = debate_signal("BUY", 1.0, True, "unknown")

        self.assertFalse(invalid_confidence.approved)
        self.assertFalse(unknown_strategy.approved)

    def test_committee_returns_each_role_opinion(self):
        verdict = debate_signal("BUY", 0.8, True, BASELINE_STRATEGY)

        self.assertTrue(verdict.approved)
        self.assertEqual(
            tuple(opinion.role for opinion in verdict.opinions),
            ("Strategy agent", "Evidence agent", "Risk manager", "Coordinator"),
        )
        self.assertTrue(all(opinion.approved for opinion in verdict.opinions))

    def test_risk_manager_veto_is_reflected_in_committee(self):
        verdict = debate_signal("BUY", 0.8, False, BASELINE_STRATEGY)

        self.assertFalse(verdict.approved)
        self.assertFalse(verdict.opinions[2].approved)
        self.assertFalse(verdict.opinions[3].approved)


if __name__ == "__main__":
    unittest.main()
