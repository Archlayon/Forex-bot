"""Focused offline tests for the real reserve-to-submit coordinator boundary.

These tests use a real temporary SQLite order-state store and fake callbacks only.
Diagnostic tests explicitly instrument the source-level stop and/or the namespace
proof bit so they can exercise deeper code paths; they do not alter production
code, enable a Windows candidate, or contact MT5/network services.
"""
from __future__ import annotations

import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import desk_runtime
from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator


SYMBOL = "EURUSD"
BAR = 1_735_689_600
ACCOUNT = {
    "account_login": 77,
    "account_server": "Practice-A",
    "account_trade_mode": 0,
}


def _blocked_network(*args, **kwargs):
    raise AssertionError("offline test guard: network access is forbidden")


class HandoffFailClosedBoundaries(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="handoff-boundary-")
        self.addCleanup(self._tmp.cleanup)
        self.directory = Path(self._tmp.name)
        self.store = DemoOrderStateStore(self.directory / "journal.sqlite3")
        self.addCleanup(self.store.close)
        self.coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
        self.coordinator.order_state = self.store
        self.coordinator._orders_attempted_bars = set()
        self.network_connect = mock.patch.object(socket.socket, "connect", _blocked_network)
        self.create_connection = mock.patch.object(socket, "create_connection", _blocked_network)
        self.network_connect.start()
        self.create_connection.start()
        self.addCleanup(self.network_connect.stop)
        self.addCleanup(self.create_connection.stop)

    def _inputs(self, submit, bar=BAR):
        return dict(
            symbol=SYMBOL,
            side="BUY",
            closed_bar_timestamp=bar,
            volume=0.01,
            stop_loss=1.09,
            take_profit=1.12,
            order_type="BUY",
            submit=submit,
            **ACCOUNT,
        )

    def _assert_no_attempt(self, bar=BAR):
        self.assertIsNone(self.store.get_order_state(SYMBOL, bar))
        self.assertNotIn((SYMBOL, bar), self.coordinator._orders_attempted_bars)

    def _diagnostic_only_allow_handoff(self):
        """Test-only bypass; callers must be clearly labeled diagnostic tests.

        Both hard stops are bypassed only in this process-local test, to inspect
        real-store coordinator behavior below the permanent production gates.
        No candidate guard is installed and no source file is changed.
        """
        self.assertFalse(desk_runtime._STATE_NAMESPACE_INTEGRITY_PROVEN)
        self.assertTrue(desk_runtime.automatic_submission_stop("opening"))
        source_stop = mock.patch.object(desk_runtime, "automatic_submission_stop", lambda action: None)
        namespace_stop = mock.patch.object(desk_runtime, "_STATE_NAMESPACE_INTEGRITY_PROVEN", True)
        source_stop.start()
        namespace_stop.start()
        self.addCleanup(source_stop.stop)
        self.addCleanup(namespace_stop.stop)

    def test_unmodified_hard_stops_block_before_reservation_and_callback(self):
        """Production defaults must refuse before creating an owner token/row."""
        self.assertFalse(desk_runtime._STATE_NAMESPACE_INTEGRITY_PROVEN)
        self.assertTrue(desk_runtime.automatic_submission_stop("opening"))
        submit = mock.Mock(return_value="filled; ticket 42")
        reserve = mock.Mock(wraps=self.store.reserve_order_attempt)
        lock = mock.Mock(wraps=self.store.reservation_lock)
        self.store.reserve_order_attempt = reserve
        self.store.reservation_lock = lock

        message, acquired = self.coordinator._reserve_and_submit(**self._inputs(submit))

        self.assertFalse(acquired)
        self.assertIn("BLOCKED", message)
        submit.assert_not_called()
        lock.assert_not_called()
        reserve.assert_not_called()
        self._assert_no_attempt()

    def test_diagnostic_source_stop_bypass_still_hits_unmodified_namespace_stop(self):
        """DIAGNOSTIC ONLY: isolate namespace interlock with valid identity/store."""
        self.assertFalse(desk_runtime._STATE_NAMESPACE_INTEGRITY_PROVEN)
        # Instrument only the earlier unconditional source stop; leave the real
        # namespace interlock false and unmodified so it must block the handoff.
        source_stop = mock.patch.object(desk_runtime, "automatic_submission_stop", lambda action: None)
        source_stop.start()
        self.addCleanup(source_stop.stop)
        submit = mock.Mock(return_value="filled; ticket 42")
        reserve = mock.Mock(wraps=self.store.reserve_order_attempt)
        lock = mock.Mock(wraps=self.store.reservation_lock)
        self.store.reserve_order_attempt = reserve
        self.store.reservation_lock = lock

        message, acquired = self.coordinator._reserve_and_submit(**self._inputs(submit))

        self.assertFalse(acquired)
        self.assertIn("namespace", message.casefold())
        submit.assert_not_called()
        lock.assert_not_called()
        reserve.assert_not_called()
        self._assert_no_attempt()

    def test_diagnostic_reservation_failure_has_no_row_or_callback(self):
        """DIAGNOSTIC ONLY: failures before successful reserve create no authority."""
        self._diagnostic_only_allow_handoff()
        submit = mock.Mock(return_value="filled; ticket 42")
        reserve_error = RuntimeError("injected reservation failure before write")
        with mock.patch.object(self.store, "reserve_order_attempt", side_effect=reserve_error) as reserve:
            with self.assertRaisesRegex(RuntimeError, "before write"):
                self.coordinator._reserve_and_submit(**self._inputs(submit))
        reserve.assert_called_once()
        submit.assert_not_called()
        self._assert_no_attempt()

    def test_diagnostic_identity_verification_failure_leaves_only_unresolved_reservation(self):
        """DIAGNOSTIC ONLY: failed post-reserve verification never calls submit."""
        self._diagnostic_only_allow_handoff()
        submit = mock.Mock(return_value="filled; ticket 42")
        with mock.patch.object(
            self.store, "verify_live_identity", side_effect=RuntimeError("injected identity failure")
        ) as verify:
            with self.assertRaisesRegex(RuntimeError, "identity failure"):
                self.coordinator._reserve_and_submit(**self._inputs(submit))

        verify.assert_called_once_with()
        submit.assert_not_called()
        record = self.store.get_order_state(SYMBOL, BAR)
        self.assertIsNotNone(record)
        # The coordinator records the failed handoff as unknown (not filled or
        # rejected) so it remains reconciliable; it must not mark this bar done.
        self.assertEqual(record.state, "unknown")
        self.assertIsNone(record.broker_ticket)
        self.assertNotIn((SYMBOL, BAR), self.coordinator._orders_attempted_bars)
        # Identity failure necessarily follows durable reservation in this flow;
        # no broker callback or successful-result write follows the failure.
        retry_message, retry_acquired = self.coordinator._reserve_and_submit(**self._inputs(submit))
        self.assertFalse(retry_acquired)
        self.assertIn("reservation", retry_message.casefold())
        submit.assert_not_called()

    def test_diagnostic_callback_exception_is_unknown_and_cannot_be_retried(self):
        """DIAGNOSTIC ONLY: callback exception gets one call and a durable unknown."""
        self._diagnostic_only_allow_handoff()
        submit = mock.Mock(side_effect=OSError("fake callback outcome is ambiguous"))

        with self.assertRaisesRegex(OSError, "ambiguous"):
            self.coordinator._reserve_and_submit(**self._inputs(submit))
        record = self.store.get_order_state(SYMBOL, BAR)
        self.assertIsNotNone(record)
        self.assertEqual(record.state, "unknown")
        self.assertEqual(submit.call_count, 1)

        retry_message, retry_acquired = self.coordinator._reserve_and_submit(**self._inputs(submit))
        self.assertFalse(retry_acquired)
        self.assertIn("reservation", retry_message.casefold())
        self.assertEqual(submit.call_count, 1)
        self.assertEqual(self.store.get_order_state(SYMBOL, BAR).state, "unknown")

    def test_diagnostic_uncertain_callback_result_is_unknown_and_cannot_be_retried(self):
        """DIAGNOSTIC ONLY: untyped timeout-like result consumes the bar once."""
        self._diagnostic_only_allow_handoff()
        submit = mock.Mock(return_value="gateway timed out; outcome unavailable")

        result, acquired = self.coordinator._reserve_and_submit(**self._inputs(submit))
        self.assertEqual(result, "gateway timed out; outcome unavailable")
        self.assertTrue(acquired)
        self.assertEqual(self.store.get_order_state(SYMBOL, BAR).state, "unknown")
        self.assertEqual(submit.call_count, 1)

        retry_message, retry_acquired = self.coordinator._reserve_and_submit(**self._inputs(submit))
        self.assertFalse(retry_acquired)
        self.assertIn("reservation", retry_message.casefold())
        self.assertEqual(submit.call_count, 1)
        self.assertEqual(self.store.get_order_state(SYMBOL, BAR).state, "unknown")


if __name__ == "__main__":
    unittest.main()
