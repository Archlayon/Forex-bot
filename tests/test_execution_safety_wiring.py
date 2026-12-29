"""Focused tests for final-entry safety wiring."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from desk_agents import PairAnalysis
from desk_order_state import DemoOrderStateStore
from desk_risk import RiskGuard
from mt5_demo import PairSnapshot


class ExecutionSafetyWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analysis = PairAnalysis(
            "EURUSD", "BUY", 1.1, 1.12, 1.09, 55, 0.01, 0.005,
            "London", "test signal", (),
        )
        self.pair = PairSnapshot(
            "EURUSD", "EURUSD", (), 1.1, 1.1001, 0.0001,
            0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0, (), point=0.00001,
        )

    def test_risk_guard_rejects_missing_free_margin_or_stop(self) -> None:
        guard = RiskGuard(max_correlated_exposure_percent=0)
        missing_margin = guard.validate_entry(
            pair=self.pair, analysis=self.analysis, equity=10_000,
            free_margin=None, risk_percent=0.5, reward_risk=2,
            open_position_count=0,
        )
        self.assertTrue(missing_margin.blocked)
        no_stop = PairAnalysis(
            "EURUSD", "BUY", 1.1, 1.12, 1.09, 55, 0.01, None,
            "London", "test signal", (),
        )
        missing_stop = guard.validate_entry(
            pair=self.pair, analysis=no_stop, equity=10_000,
            free_margin=8_000, risk_percent=0.5, reward_risk=2,
            open_position_count=0,
        )
        self.assertTrue(missing_stop.blocked)


    def test_risk_guard_measures_spread_in_broker_points(self) -> None:
        guard = RiskGuard(max_spread_points=20, max_correlated_exposure_percent=0)
        wide_spread = PairSnapshot(
            "EURUSD", "EURUSD", (), 1.1, 1.1003, 0.0003,
            0.0001, 10.0, 0.01, 10.0, 0.01, 5, 0.0, (), point=0.00001,
        )
        result = guard.validate_entry(
            pair=wide_spread, analysis=self.analysis, equity=10_000,
            free_margin=8_000, risk_percent=0.5, reward_risk=2,
            open_position_count=0,
        )
        self.assertTrue(result.blocked)
        self.assertIn("30.0 points", result.reason)

    def test_unresolved_attempt_survives_restart_and_blocks_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            journal = Path(temporary) / "journal.sqlite3"
            first = DemoOrderStateStore(journal)
            first.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=123456,
                volume=0.01, stop_loss=1.095, take_profit=1.11,
            )
            first.close()
            restarted = DemoOrderStateStore(journal)
            self.assertEqual(len(restarted.unresolved_order_attempts()), 1)
            restarted.reconcile_order_unknown(
                symbol="EURUSD", closed_bar_timestamp=123456,
                reason="No broker receipt after restart.",
            )
            record = restarted.get_order_state("EURUSD", 123456)
            self.assertEqual(record.state, "unknown")
            self.assertTrue(restarted.has_order_attempt("EURUSD", 123456))
            restarted.close()

    def test_filled_record_is_not_left_unresolved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = DemoOrderStateStore(Path(temporary) / "journal.sqlite3")
            reservation = store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=99,
                volume=0.01, stop_loss=1.095, take_profit=1.11,
            )
            store.mark_order_filled(
                symbol="EURUSD", closed_bar_timestamp=99, broker_ticket=42,
                reservation_token=reservation.owner_token,
            )
            self.assertFalse(store.unresolved_order_attempts())
            store.close()


if __name__ == "__main__":
    unittest.main()
