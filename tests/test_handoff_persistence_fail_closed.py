"""Offline unit tests for order-outcome persistence and the production stop.

Persistence cases call the persistence helper directly with SQLite reservations
and fake receipts; they never enter submission. The sole coordinator-path test
keeps the production gates unpatched and verifies they stop before reservation
or callback.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import desk_runtime
from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator, _OrderOutcomePersistenceError, _persist_order_result
from mt5_demo import OrderReceipt


SYMBOL = "EURUSD"
BAR = 1_735_689_600
ACCOUNT = {
    "account_login": 77,
    "account_server": "Practice-A",
    "account_trade_mode": 0,
}


class HandoffPersistenceFailClosedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="handoff-persistence-")
        self.addCleanup(temporary.cleanup)
        self.store = DemoOrderStateStore(Path(temporary.name) / "journal.sqlite3")
        self.addCleanup(self.store.close)

    def _reservation(self, bar):
        reservation = self.store.reserve_order_attempt(
            symbol=SYMBOL,
            side="BUY",
            closed_bar_timestamp=bar,
            volume=0.01,
            stop_loss=1.09,
            take_profit=1.12,
            order_type="BUY",
            **ACCOUNT,
        )
        self.assertTrue(reservation.acquired)
        self.assertIsNotNone(reservation.owner_token)
        return reservation

    @staticmethod
    def _filled_receipt():
        return OrderReceipt(
            "simulated exact fill",
            state="filled",
            broker_ticket=4242,
            executed_volume=0.01,
            requested_volume=0.01,
        )

    def _persist(self, bar, token, receipt=None):
        return _persist_order_result(
            self.store,
            symbol=SYMBOL,
            actual_symbol=SYMBOL,
            side="BUY",
            closed_bar_timestamp=bar,
            action=receipt or self._filled_receipt(),
            reservation_token=token,
        )

    def test_exact_fake_receipt_persists_filled_outcome(self):
        reservation = self._reservation(BAR)

        outcome = self._persist(BAR, reservation.owner_token)

        self.assertEqual(outcome, ("filled", 4242))
        record = self.store.get_order_state(SYMBOL, BAR)
        self.assertEqual(record.state, "filled")
        self.assertEqual(record.broker_ticket, 4242)
        self.assertEqual(record.executed_volume, 0.01)

    def test_false_transition_result_fails_closed(self):
        bar = BAR + 1
        reservation = self._reservation(bar)

        with mock.patch.object(self.store, "mark_order_filled", return_value=False) as persist:
            with self.assertRaisesRegex(_OrderOutcomePersistenceError, "did not confirm"):
                self._persist(bar, reservation.owner_token)

        persist.assert_called_once()
        self.assertEqual(self.store.get_order_state(SYMBOL, bar).state, "submitted")

    def test_transition_exception_fails_closed(self):
        bar = BAR + 2
        reservation = self._reservation(bar)

        with mock.patch.object(
            self.store, "mark_order_filled", side_effect=OSError("injected persistence failure")
        ) as persist:
            with self.assertRaisesRegex(_OrderOutcomePersistenceError, "raised OSError"):
                self._persist(bar, reservation.owner_token)

        persist.assert_called_once()
        self.assertEqual(self.store.get_order_state(SYMBOL, bar).state, "submitted")

    def test_unpatched_production_gates_stop_before_callback_or_reservation(self):
        self.assertFalse(desk_runtime._STATE_NAMESPACE_INTEGRITY_PROVEN)
        self.assertTrue(desk_runtime.automatic_submission_stop("opening"))
        coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
        coordinator.order_state = self.store
        coordinator._orders_attempted_bars = set()
        submit = mock.Mock(return_value=self._filled_receipt())

        message, acquired = coordinator._reserve_and_submit(
            symbol=SYMBOL,
            side="BUY",
            closed_bar_timestamp=BAR,
            volume=0.01,
            stop_loss=1.09,
            take_profit=1.12,
            order_type="BUY",
            submit=submit,
            **ACCOUNT,
        )

        self.assertFalse(acquired)
        self.assertIn("BLOCKED", message)
        submit.assert_not_called()
        self.assertIsNone(self.store.get_order_state(SYMBOL, BAR))


if __name__ == "__main__":
    unittest.main()
