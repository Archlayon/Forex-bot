"""Crash/restart and process-race tests for insert-only bar reservations."""
from __future__ import annotations

import multiprocessing
import tempfile
import unittest
from pathlib import Path

from desk_order_state import DemoOrderStateStore, OrderStateRecord


def _reserve_in_process(db_journal: str, proposal: dict, start_event, ready_queue, result_queue) -> None:
    """Create an independent store/process and race to reserve the same bar."""
    store = DemoOrderStateStore(Path(db_journal))
    try:
        ready_queue.put("ready")
        if not start_event.wait(15):
            raise TimeoutError("parent did not release reservation race")
        record = store.record_order_attempt(**proposal)
        result_queue.put(record)
    except BaseException as exc:
        result_queue.put(("error", repr(exc)))
        raise
    finally:
        store.close()


class InsertOnlyOrderReservationTests(unittest.TestCase):
    def _proposal(self, *, bar: int, side: str = "BUY", volume: float = 0.01) -> dict:
        return {
            "symbol": "EURUSD",
            "side": side,
            "closed_bar_timestamp": bar,
            "volume": volume,
            "stop_loss": 1.095,
            "take_profit": 1.11,
            "order_type": side,
        }

    def test_multiprocess_race_returns_one_winner_and_refreshes_existing_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            journal = Path(temporary) / "journal.sqlite3"
            observer = DemoOrderStateStore(journal)  # Deliberately cache an empty DB.
            bar = 1700000000
            proposals = [
                self._proposal(bar=bar, side="BUY", volume=0.01),
                self._proposal(bar=bar, side="SELL", volume=0.07),
            ]
            context = multiprocessing.get_context("spawn")
            start_event = context.Event()
            ready_queue = context.Queue()
            result_queue = context.Queue()
            processes = [
                context.Process(
                    target=_reserve_in_process,
                    args=(str(journal), proposal, start_event, ready_queue, result_queue),
                )
                for proposal in proposals
            ]
            try:
                for process in processes:
                    process.start()
                for _ in processes:
                    self.assertEqual(ready_queue.get(timeout=20), "ready")
                start_event.set()
                for process in processes:
                    process.join(20)
                    self.assertFalse(process.is_alive(), "reservation worker hung")
                    self.assertEqual(process.exitcode, 0)
                results = [result_queue.get(timeout=5) for _ in processes]
                self.assertTrue(
                    all(isinstance(record, OrderStateRecord) for record in results),
                    results,
                )
                self.assertEqual(results[0], results[1])
                winner = results[0]
                self.assertIn(winner.side, {"BUY", "SELL"})
                self.assertEqual(winner.state, "submitted")
                self.assertEqual(winner.volume, 0.01 if winner.side == "BUY" else 0.07)

                # A store that existed before the race must read the committed
                # row, not its stale empty cache, and restart must keep it.
                self.assertEqual(observer.get_order_state("EURUSD", bar), winner)
                self.assertEqual(observer.unresolved_order_attempts(), (winner,))
                restarted = DemoOrderStateStore(journal)
                try:
                    self.assertEqual(restarted.get_order_state("EURUSD", bar), winner)
                    self.assertTrue(restarted.has_order_attempt("EURUSD", bar))
                finally:
                    restarted.close()
            finally:
                start_event.set()
                for process in processes:
                    if process.is_alive():
                        process.terminate()
                        process.join(5)
                observer.close()
                ready_queue.close()
                result_queue.close()

    def test_conflict_preserves_unresolved_attempt_through_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            journal = Path(temporary) / "journal.sqlite3"
            observer = DemoOrderStateStore(journal)  # Keep an initially stale cache.
            store = DemoOrderStateStore(journal)
            original_reservation = store.reserve_order_attempt(**self._proposal(bar=101))
            original = original_reservation.record
            store.mark_order_unknown(
                symbol="EURUSD", closed_bar_timestamp=101, reason="receipt missing",
                reservation_token=original_reservation.owner_token,
            )
            unresolved = observer.get_order_state("EURUSD", 101)
            self.assertEqual(unresolved.state, "unknown")
            collision = observer.record_order_attempt(
                **self._proposal(bar=101, side="SELL", volume=0.09)
            )
            self.assertEqual(collision, unresolved)
            self.assertEqual(collision.order_attempted_at, original.order_attempted_at)
            self.assertEqual(collision.side, "BUY")
            self.assertEqual(collision.comment, "receipt missing")
            self.assertEqual(observer.unresolved_order_attempts(), (collision,))
            store.close()
            observer.close()

            restarted = DemoOrderStateStore(journal)
            try:
                after_restart = restarted.record_order_attempt(
                    **self._proposal(bar=101, side="SELL", volume=0.12)
                )
                self.assertEqual(after_restart.state, "unknown")
                self.assertEqual(after_restart.comment, "receipt missing")
                self.assertEqual(after_restart.side, "BUY")
                self.assertEqual(restarted.unresolved_order_attempts(), (after_restart,))
            finally:
                restarted.close()

    def test_conflict_preserves_terminal_rejected_state_and_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            journal = Path(temporary) / "journal.sqlite3"
            store = DemoOrderStateStore(journal)
            reservation = store.reserve_order_attempt(**self._proposal(bar=202))
            store.mark_order_rejected(
                symbol="EURUSD", closed_bar_timestamp=202, reason="broker rejected",
                reservation_token=reservation.owner_token,
            )
            terminal = store.get_order_state("EURUSD", 202)
            collision = store.record_order_attempt(
                **self._proposal(bar=202, side="SELL", volume=0.08)
            )
            self.assertEqual(collision, terminal)
            self.assertEqual(collision.state, "rejected")
            self.assertEqual(collision.comment, "broker rejected")
            self.assertEqual(collision.side, "BUY")
            self.assertFalse(store.unresolved_order_attempts())
            store.close()

            restarted = DemoOrderStateStore(journal)
            try:
                self.assertEqual(
                    restarted.record_order_attempt(
                        **self._proposal(bar=202, side="SELL", volume=0.1)
                    ),
                    terminal,
                )
            finally:
                restarted.close()

    def test_conflict_preserves_filled_terminal_state_and_ticket(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            journal = Path(temporary) / "journal.sqlite3"
            store = DemoOrderStateStore(journal)
            reservation = store.reserve_order_attempt(**self._proposal(bar=303))
            store.mark_order_filled(
                symbol="EURUSD", closed_bar_timestamp=303, broker_ticket=87654321,
                magic_number=71001, comment="confirmed fill",
                reservation_token=reservation.owner_token,
            )
            filled = store.get_order_state("EURUSD", 303)
            collision = store.record_order_attempt(
                **self._proposal(bar=303, side="SELL", volume=0.05)
            )
            self.assertEqual(collision, filled)
            self.assertEqual(collision.state, "filled")
            self.assertEqual(collision.broker_ticket, 87654321)
            self.assertEqual(collision.magic_number, 71001)
            self.assertEqual(collision.comment, "confirmed fill")
            self.assertFalse(store.unresolved_order_attempts())
            store.close()

            restarted = DemoOrderStateStore(journal)
            try:
                self.assertEqual(restarted.get_order_state("EURUSD", 303), filled)
            finally:
                restarted.close()


if __name__ == "__main__":
    unittest.main()
