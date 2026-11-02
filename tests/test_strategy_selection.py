import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from desk_agents import Candle
from desk_backtest import BacktestMetrics, BacktestReport
from desk_strategy import (
    BASELINE_STRATEGY,
    MEAN_REVERSION_STRATEGY,
    STRATEGY_CANDIDATES,
    STRATEGY_LIBRARY_VERSION,
    strategy_signal,
)
from strategy_selection import (
    StrategySelectionStore,
    rank_strategy_candidates,
)


def metrics(trades: int, net_r: float, max_drawdown_r: float = 1.0) -> BacktestMetrics:
    wins = trades if net_r > 0 else 0
    losses = trades - wins
    return BacktestMetrics(
        trades,
        wins,
        losses,
        100.0 * wins / trades if trades else 0.0,
        net_r,
        net_r / trades if trades else 0.0,
        1.5 if net_r > 0 else 0.5,
        max_drawdown_r,
        0,
        1_000,
        2_000,
    )


def candidate_report(strategy_id: str, fold_nets: tuple[float, ...], holdout_net: float) -> BacktestReport:
    folds = tuple(metrics(10, net) for net in fold_nets)
    return BacktestReport(
        "EURUSD",
        10_000,
        metrics(50, sum(fold_nets)),
        metrics(10, holdout_net),
        folds,
        "cost inputs",
        "fixed-rule diagnostic",
        strategy_id=strategy_id,
    )


class StrategyRankingTests(unittest.TestCase):
    def test_candidate_ranking_uses_walk_forward_not_holdout(self):
        reports = [
            candidate_report(
                strategy_id,
                (2.0, 2.0, 2.0, 2.0, -0.5)
                if strategy_id == BASELINE_STRATEGY
                else (0.25, 0.25, 0.25, 0.25, 0.25),
                100.0 if strategy_id != BASELINE_STRATEGY else -100.0,
            )
            for strategy_id in STRATEGY_CANDIDATES
        ]

        recommendation = rank_strategy_candidates(reports)

        self.assertEqual(recommendation.strategy_id, BASELINE_STRATEGY)
        self.assertIn("Holdout results were excluded", recommendation.reason)
        self.assertEqual(len(recommendation.scores), len(STRATEGY_CANDIDATES))

    def test_no_candidate_is_recommended_without_minimum_evidence(self):
        reports = [
            candidate_report(strategy_id, (0.1, 0.1, 0.1, 0.1, 0.1), 50.0)
            for strategy_id in STRATEGY_CANDIDATES
        ]

        recommendation = rank_strategy_candidates(reports)

        self.assertIsNone(recommendation.strategy_id)
        self.assertIn("No candidate met", recommendation.reason)
        self.assertTrue(all(not score.eligible for score in recommendation.scores))

    def test_recent_realized_loss_streak_blocks_candidate_recommendation(self):
        reports = [
            candidate_report(strategy_id, (2, 2, 2, 2, 2), 0)
            for strategy_id in STRATEGY_CANDIDATES
        ]

        recommendation = rank_strategy_candidates(
            reports,
            {BASELINE_STRATEGY: (-0.5, -0.75, -0.25)},
        )

        self.assertNotEqual(recommendation.strategy_id, BASELINE_STRATEGY)
        baseline = next(
            score
            for score in recommendation.scores
            if score.strategy_id == BASELINE_STRATEGY
        )
        self.assertFalse(baseline.eligible)
        self.assertEqual(baseline.realized_trades, 3)
        self.assertIn("new entries are paused", baseline.reason)

    def test_candidate_set_must_be_complete_and_unique(self):
        report = candidate_report(BASELINE_STRATEGY, (2, 2, 2, 2, 2), 0)
        with self.assertRaisesRegex(ValueError, "exactly once"):
            rank_strategy_candidates((report,))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            rank_strategy_candidates((report, report))


class StrategySelectionStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = StrategySelectionStore(Path(self.temporary.name) / "strategies.json")
        reports = [
            candidate_report(
                strategy_id,
                (2.0, 2.0, 2.0, 2.0, -0.5)
                if strategy_id == BASELINE_STRATEGY
                else (-1.0, -1.0, -1.0, -1.0, -1.0),
                1.0,
            )
            for strategy_id in STRATEGY_CANDIDATES
        ]
        self.recommendation = rank_strategy_candidates(reports)

    def tearDown(self):
        self.temporary.cleanup()

    def test_demo_auto_selection_and_live_approval_are_separate(self):
        self.store.record_evaluation(
            "EURUSD",
            3_000,
            self.recommendation,
            account_login=77,
            auto_select_demo=True,
            now=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )

        self.assertEqual(self.store.demo_strategy("EURUSD", 77), BASELINE_STRATEGY)
        self.assertIsNone(self.store.live_strategy("EURUSD", 77))
        self.assertEqual(self.store.demo_strategy("EURUSD", 88), BASELINE_STRATEGY)
        self.assertIsNone(self.store.live_strategy("EURUSD", 88))
        self.assertIsNone(self.store.latest_evaluation("EURUSD", 88))
        with self.assertRaisesRegex(RuntimeError, "did not meet"):
            self.store.approve_live("EURUSD", STRATEGY_CANDIDATES[1], 77)
        self.store.approve_live("EURUSD", BASELINE_STRATEGY, 77)
        self.assertEqual(self.store.live_strategy("EURUSD", 77), BASELINE_STRATEGY)

    def test_daily_schedule_requires_new_completed_history(self):
        first_day = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        self.assertTrue(
            self.store.should_evaluate(
                "EURUSD", 3_000, account_login=77, now=first_day
            )
        )
        self.store.record_evaluation(
            "EURUSD",
            3_000,
            self.recommendation,
            account_login=77,
            now=first_day,
        )

        self.assertFalse(
            self.store.should_evaluate(
                "EURUSD", 3_001, account_login=77, now=first_day
            )
        )
        self.assertFalse(
            self.store.should_evaluate(
                "EURUSD",
                3_000,
                account_login=77,
                now=datetime(2026, 1, 2, 12, tzinfo=timezone.utc),
            )
        )
        self.assertTrue(
            self.store.should_evaluate(
                "EURUSD",
                3_001,
                account_login=77,
                now=datetime(2026, 1, 2, 12, tzinfo=timezone.utc),
            )
        )

    def test_library_version_change_requires_live_reapproval(self):
        self.store.record_evaluation(
            "EURUSD",
            3_000,
            self.recommendation,
            account_login=77,
            auto_select_demo=True,
        )
        self.store.approve_live("EURUSD", BASELINE_STRATEGY, 77)
        data = json.loads(self.store.path.read_text(encoding="utf-8"))
        data["live_approved"]["77:EURUSD"]["strategy_version"] = "old-version"
        data["demo_active"]["77:EURUSD"]["strategy_version"] = "old-version"
        self.store.path.write_text(json.dumps(data), encoding="utf-8")

        self.assertIsNone(self.store.live_strategy("EURUSD", 77))
        self.assertEqual(self.store.demo_strategy("EURUSD", 77), BASELINE_STRATEGY)
        self.assertEqual(STRATEGY_LIBRARY_VERSION, "v1")

    def test_old_candidate_evaluation_cannot_approve_current_live_strategy(self):
        self.store.record_evaluation(
            "EURUSD",
            3_000,
            self.recommendation,
            account_login=77,
        )
        data = json.loads(self.store.path.read_text(encoding="utf-8"))
        data["evaluations"]["77:EURUSD"]["strategy_version"] = "old-version"
        self.store.path.write_text(json.dumps(data), encoding="utf-8")

        self.assertNotIn("77:EURUSD", data["demo_active"])
        with self.assertRaisesRegex(RuntimeError, "older strategy-library version"):
            self.store.approve_live("EURUSD", BASELINE_STRATEGY, 77)

    def test_corrupt_state_is_reported_instead_of_silently_reset(self):
        self.store.path.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Could not read"):
            self.store.demo_strategy("EURUSD", 77)


class StrategySignalTests(unittest.TestCase):
    def test_mean_reversion_candidate_has_distinct_entry_conditions(self):
        closes = [100.0 - index for index in range(15)] + [96.0]
        candles = tuple(
            Candle(index, close, close + 0.1, close - 0.1, close)
            for index, close in enumerate(closes)
        )

        signal = strategy_signal(
            MEAN_REVERSION_STRATEGY,
            "FLAT",
            "FLAT",
            "FLAT",
            "FLAT",
            "FLAT",
            candles,
            len(candles) - 1,
        )

        self.assertEqual(signal, "BUY")


if __name__ == "__main__":
    unittest.main()
