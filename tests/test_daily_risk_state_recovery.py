"""Restart regressions for deterministic, validated daily-risk recovery."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from desk_order_state import DemoOrderStateStore


class DailyRiskStateRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.state_root = Path(self.temporary.name) / "state"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _update(self, store: DemoOrderStateStore, trade_date: str, losses: int) -> None:
        store.update_daily_risk(
            trade_date=trade_date,
            consecutive_losses=losses,
            equity_high_water_mark=1000.0 + losses,
            daily_realized_loss=float(losses),
            equity_including_floating_low=900.0 - losses,
        )

    def test_restart_recovers_latest_canonical_risk_date(self) -> None:
        store = DemoOrderStateStore(self.state_root)
        self._update(store, "2026-12-21", 1)
        self._update(store, "2026-12-22", 4)
        store.close()

        restarted = DemoOrderStateStore(self.state_root)
        try:
            state = restarted.get_daily_risk_state()
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual(state.trade_date, "2026-12-22")
            self.assertEqual(state.consecutive_losses, 4)
            self.assertEqual(state.daily_realized_loss, 4.0)
        finally:
            restarted.close()

    def test_corrupt_persisted_risk_row_blocks_store_recovery(self) -> None:
        store = DemoOrderStateStore(self.state_root)
        db_path = store._db_path
        store.close()
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "INSERT INTO daily_risk_state "
                "(trade_date, consecutive_losses, daily_realized_loss) "
                "VALUES (?, ?, ?)",
                ("2026-12-22", -1, 0.0),
            )

        with self.assertRaisesRegex(RuntimeError, "daily-risk state"):
            DemoOrderStateStore(self.state_root)

    def test_update_rejects_noncanonical_date_and_invalid_loss_count(self) -> None:
        store = DemoOrderStateStore(self.state_root)
        try:
            with self.assertRaises(ValueError):
                self._update(store, "20261222", 1)
            with self.assertRaises(ValueError):
                self._update(store, "2026-12-22", -1)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
