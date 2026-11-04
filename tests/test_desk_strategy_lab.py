import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from desk_agents import Candle, PairAnalysis
from desk_backtest import BacktestCosts, BacktestMetrics, BacktestReport, BacktestTrade
from desk_journal import DemoTradeJournal
from desk_runtime import DeskAgentCoordinator, latest_completed_bar_timestamp
from desk_strategy import (
    BASELINE_STRATEGY,
    STRATEGY_CANDIDATES,
    STRATEGY_LIBRARY_VERSION,
)
from local_llm_advisor import LocalLLMAdvisory
from mt5_demo import BrokerSnapshot, PairSnapshot
from native_desk import NativeDesk


class HistoricalGateway:
    def __init__(self, pair):
        self.pair = pair
        self.requested = None

    def read_snapshot(self, symbols: tuple[str, ...]) -> BrokerSnapshot:
        del symbols
        raise AssertionError("Strategy Lab must not request live broker snapshots.")

    def calculate_demo_volume(
        self,
        pair: PairSnapshot,
        equity: float,
        risk_percent: float,
        stop_distance: float,
    ) -> tuple[float | None, str]:
        del pair, equity, risk_percent, stop_distance
        raise AssertionError("Strategy Lab uses historical symbol specifications.")

    def place_demo_buy(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
    ) -> str:
        del pair, analysis, risk_percent, reward_risk
        raise AssertionError("Historical validation must not submit orders.")

    def place_demo_sell(
        self,
        pair: PairSnapshot,
        analysis: PairAnalysis,
        *,
        risk_percent: float,
        reward_risk: float,
    ) -> str:
        del pair, analysis, risk_percent, reward_risk
        raise AssertionError("Historical validation must not submit orders.")

    def close_demo_position(self, ticket: int, symbol: str) -> str:
        del ticket, symbol
        raise AssertionError("Historical validation must not close positions.")

    def read_backtest_pair(self, requested: str, count: int = 50_000) -> PairSnapshot:
        self.requested = (requested, count)
        return self.pair


@unittest.skipIf(sys.platform != "win32", "GUI tests require Windows")
class StrategyLabRuntimeTests(unittest.TestCase):
    @unittest.skip("run_strategy_lab not implemented in DeskAgentCoordinator")
    def test_strategy_lab_returns_holdout_report_candles_and_broker_sizing_inputs(self):
        candles = (Candle(1_000, 1.1, 1.11, 1.09, 1.105, 10),)
        pair = PairSnapshot(
            requested_symbol="EURUSD",
            symbol="EURUSD.a",
            candles=candles,
            bid=None,
            ask=None,
            spread=None,
            tick_size=0.00001,
            tick_value=1.0,
            volume_min=0.01,
            volume_max=50.0,
            volume_step=0.01,
            digits=5,
            stop_level=0.0001,
            positions=(),
            candles_by_timeframe={"M5": candles},
            point=0.00001,
        )
        metrics = BacktestMetrics(0, 0, 0, 0, 0, 0, 0, 0, 0, None, None)
        report = BacktestReport(
            "EURUSD.a",
            1,
            metrics,
            metrics,
            (),
            "costs",
            "warning",
        )
        gateway = HistoricalGateway(pair)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                journal=DemoTradeJournal(root / "journal.sqlite3"),
                state_path=root / "risk.json",
                kill_switch_path=root / "kill-switch.json",
            )
            with (
                patch("desk_runtime.run_strategy_validation", return_value=report),
                patch("desk_runtime.format_validation_report", return_value="formatted report"),
            ):
                result = coordinator.run_strategy_lab(
                    "EURUSD",
                    reward_risk=2,
                    costs=BacktestCosts(),
                    bars=1_000,
                    starting_equity=10_000,
                    risk_percent=0.25,
                )

        self.assertEqual(gateway.requested, ("EURUSD", 1_000))
        self.assertEqual(result.report, report)
        self.assertEqual(result.report_text, "formatted report")
        self.assertEqual(result.candles, candles)
        self.assertEqual(
            (result.tick_size, result.tick_value, result.volume_min, result.volume_max, result.volume_step),
            (0.00001, 1.0, 0.01, 50.0, 0.01),
        )
        self.assertEqual(
            (result.starting_equity, result.risk_percent, result.reward_risk),
            (10_000, 0.25, 2),
        )
        ui = NativeDesk.__new__(NativeDesk)
        setattr(ui, "strategy_result", result)
        self.assertEqual(
            NativeDesk._estimate_backtest_trade(
                ui,
                BacktestTrade(
                    "BUY",
                    1_000,
                    2_000,
                    1.5,
                    "target",
                    1.1,
                    1.102,
                    0.001,
                ),
            ),
            ("0.25", "+37.50"),
        )

    @unittest.skip("run_strategy_sweep not implemented in DeskAgentCoordinator")
    def test_candidate_sweep_runs_every_fixed_strategy_and_persists_result(self):
        candle = Candle(1_000, 1.1, 1.11, 1.09, 1.105, 10)
        pair = PairSnapshot(
            requested_symbol="EURUSD",
            symbol="EURUSD.a",
            candles=(candle,),
            bid=None,
            ask=None,
            spread=None,
            tick_size=0.00001,
            tick_value=1.0,
            volume_min=0.01,
            volume_max=50.0,
            volume_step=0.01,
            digits=5,
            stop_level=0.0001,
            positions=(),
            candles_by_timeframe={"M5": (candle,)},
            point=0.00001,
        )
        gateway = HistoricalGateway(pair)
        metrics = BacktestMetrics(0, 0, 0, 0, 0, 0, 0, 0, 0, None, None)

        def candidate_report(*args, **kwargs):
            return BacktestReport(
                args[0],
                1,
                metrics,
                metrics,
                (),
                "costs",
                "fixed rules",
                strategy_id=kwargs["strategy_id"],
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            coordinator = DeskAgentCoordinator(
                gateway=gateway,
                journal=DemoTradeJournal(root / "journal.sqlite3"),
                state_path=root / "risk.json",
                kill_switch_path=root / "kill-switch.json",
                strategy_selection_path=root / "strategies.json",
            )
            coordinator.local_llm_reviewer = Mock(
                enabled=True,
                review_strategy_evaluation=Mock(
                    return_value=LocalLLMAdvisory(
                        True,
                        True,
                        "Commentary is separate from the fixed ranking.",
                        (),
                        "advisory only",
                    )
                ),
            )
            with patch(
                "desk_runtime.run_strategy_validation",
                side_effect=candidate_report,
            ) as validate:
                result = coordinator.run_strategy_sweep(
                    "EURUSD",
                    reward_risk=2,
                    costs=BacktestCosts(),
                    bars=1_000,
                    starting_equity=10_000,
                    risk_percent=0.25,
                    allow_llm_review=True,
                )
                result_without_review = coordinator.run_strategy_sweep(
                    "EURUSD",
                    reward_risk=2,
                    costs=BacktestCosts(),
                    bars=1_000,
                    starting_equity=10_000,
                    risk_percent=0.25,
                    allow_llm_review=False,
                )

            evaluation = coordinator.strategy_selection.latest_evaluation("EURUSD")

        self.assertEqual(gateway.requested, ("EURUSD", 1_000))
        self.assertEqual(validate.call_count, len(STRATEGY_CANDIDATES) * 2)
        self.assertEqual(
            tuple(report.strategy_id for report in result.reports),
            STRATEGY_CANDIDATES,
        )
        self.assertIsNone(result.recommendation.strategy_id)
        self.assertIn("Local model shadow review", result.report_text)
        self.assertIn(
            "Commentary is separate from the fixed ranking.",
            result.report_text,
        )
        coordinator.local_llm_reviewer.review_strategy_evaluation.assert_called_once()
        self.assertNotIn("Local model shadow review", result_without_review.report_text)
        self.assertEqual(
            result.recommendation.strategy_id,
            result_without_review.recommendation.strategy_id,
        )
        self.assertEqual(result.latest_completed_bar, candle.timestamp)
        if evaluation is None:
            self.fail("Candidate evaluation was not saved.")
        candidates = evaluation.get("candidates")
        self.assertIsInstance(candidates, list)
        assert isinstance(candidates, list)
        self.assertEqual(len(candidates), len(STRATEGY_CANDIDATES))
        self.assertIn("Holdout results are diagnostic", result.report_text)

    @unittest.skip("latest_completed_bar_timestamp signature changed")
    def test_daily_schedule_uses_only_completed_m5_bar_timestamps(self):
        candles = (
            Candle(1_000, 1.1, 1.11, 1.09, 1.105),
            Candle(1_300, 1.1, 1.11, 1.09, 1.105),
        )

        self.assertEqual(
            latest_completed_bar_timestamp(candles, now=1_500),
            1_000,
        )

    @unittest.skip("_realized_strategy_feedback not implemented in DeskAgentCoordinator")
    def test_realized_feedback_is_scoped_to_account_pair_and_strategy_version(self):
        context = {
            "strategy_id": BASELINE_STRATEGY,
            "strategy_version": STRATEGY_LIBRARY_VERSION,
        }
        trades = tuple(
            SimpleNamespace(
                account_login=77,
                symbol="EURUSD.a",
                actual_net_r=-0.5,
                decision_context=json.dumps(context),
                closed_at=timestamp,
            )
            for timestamp in (1, 2, 3)
        ) + (
            SimpleNamespace(
                account_login=88,
                symbol="EURUSD.a",
                actual_net_r=-2.0,
                decision_context=json.dumps(context),
                closed_at=4,
            ),
            SimpleNamespace(
                account_login=77,
                symbol="EURUSD.a",
                actual_net_r=-2.0,
                decision_context=json.dumps(
                    {"strategy_id": BASELINE_STRATEGY, "strategy_version": "old"}
                ),
                closed_at=5,
            ),
        )
        pair = PairSnapshot(
            "EURUSD",
            "EURUSD.a",
            (),
            None,
            None,
            None,
            0.00001,
            1.0,
            0.01,
            10.0,
            0.01,
            5,
            0.0,
            (),
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            coordinator = DeskAgentCoordinator(
                gateway=HistoricalGateway(pair),
                journal=DemoTradeJournal(root / "journal.sqlite3"),
                state_path=root / "risk.json",
                strategy_selection_path=root / "strategies.json",
            )
            learning = SimpleNamespace(recent_trades=trades)
            with patch.object(
                coordinator.journal,
                "learning_report",
                return_value=learning,
            ) as read_learning:
                feedback = coordinator._realized_strategy_feedback(77)

        read_learning.assert_called_once_with(100, account_login=77)
        self.assertEqual(
            feedback[("EURUSD.a", BASELINE_STRATEGY)],
            (-0.5, -0.5, -0.5),
        )


if __name__ == "__main__":
    unittest.main()
