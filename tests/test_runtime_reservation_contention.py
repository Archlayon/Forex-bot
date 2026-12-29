"""Offline runtime submission contention tests; no broker gateway is used."""
from __future__ import annotations

import multiprocessing
import tempfile
import unittest
from pathlib import Path

from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator


def _runtime_submit_worker(db_path, ready, start, calls, results):
    coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
    coordinator.order_state = DemoOrderStateStore(Path(db_path))
    coordinator._orders_attempted_bars = set()
    ready.put(True)
    if not start.wait(20):
        raise TimeoutError("contention start gate timed out")

    def fake_place_order():
        with calls.get_lock():
            calls.value += 1
        return "REJECTED: fake offline broker refusal"

    action, won = coordinator._reserve_and_submit(
        symbol="EURUSD", side="BUY", closed_bar_timestamp=123456,
        volume=0.01, stop_loss=1.09, take_profit=1.12,
        order_type="BUY", submit=fake_place_order,
    )
    if not won:
        # A losing process has no capability to alter the winner's outcome.
        coordinator.order_state.mark_order_filled(
            symbol="EURUSD", closed_bar_timestamp=123456, broker_ticket=999,
        )
        coordinator.order_state.mark_order_rejected(
            symbol="EURUSD", closed_bar_timestamp=123456, reason="loser overwrite",
        )
    results.put((won, action))
    coordinator.order_state.close()


class RuntimeReservationContentionTests(unittest.TestCase):
    def test_two_runtime_processes_invoke_place_order_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "journal.sqlite3")
            ctx = multiprocessing.get_context("spawn")
            ready, start, results = ctx.Queue(), ctx.Event(), ctx.Queue()
            calls = ctx.Value("i", 0)
            workers = [ctx.Process(target=_runtime_submit_worker,
                       args=(db_path, ready, start, calls, results)) for _ in range(2)]
            try:
                for worker in workers:
                    worker.start()
                self.assertTrue(ready.get(timeout=20))
                self.assertTrue(ready.get(timeout=20))
                start.set()
                for worker in workers:
                    worker.join(25)
                    self.assertFalse(worker.is_alive(), "runtime worker hung")
                    self.assertEqual(worker.exitcode, 0)
                outcomes = [results.get(timeout=5) for _ in workers]
                self.assertEqual(sum(1 for won, _ in outcomes if won), 1, outcomes)
                self.assertEqual(calls.value, 1)
                store = DemoOrderStateStore(Path(db_path))
                try:
                    record = store.get_order_state("EURUSD", 123456)
                    self.assertEqual(record.state, "rejected")
                    self.assertEqual(record.comment, "REJECTED: fake offline broker refusal")
                    self.assertNotEqual(record.broker_ticket, 999)
                finally:
                    store.close()
            finally:
                start.set()
                for worker in workers:
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(5)
                ready.close()
                results.close()

    def test_exception_remains_unresolved_after_restart_and_blocks_loser(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "journal.sqlite3"
            first = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
            first.order_state = DemoOrderStateStore(journal)
            first._orders_attempted_bars = set()
            def fail_submit():
                raise OSError("offline fake submission failure")
            with self.assertRaisesRegex(OSError, "offline fake"):
                first._reserve_and_submit(
                    symbol="USDJPY", side="BUY", closed_bar_timestamp=55,
                    volume=0.01, stop_loss=150, take_profit=152,
                    order_type="BUY", submit=fail_submit,
                )
            first.order_state.close()
            restarted = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
            restarted.order_state = DemoOrderStateStore(journal)
            restarted._orders_attempted_bars = set()
            calls = []
            action, won = restarted._reserve_and_submit(
                symbol="USDJPY", side="BUY", closed_bar_timestamp=55,
                volume=0.02, stop_loss=150, take_profit=152,
                order_type="BUY", submit=lambda: calls.append("send") or "filled ticket 1",
            )
            self.assertFalse(won)
            self.assertEqual(calls, [])
            record = restarted.order_state.get_order_state("USDJPY", 55)
            self.assertEqual(record.state, "unknown")
            self.assertIn("already", action.lower())
            restarted.order_state.close()

    def test_single_runtime_winner_can_record_positive_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
            coordinator.order_state = DemoOrderStateStore(Path(tmp) / "journal.sqlite3")
            coordinator._orders_attempted_bars = set()
            calls = []
            action, won = coordinator._reserve_and_submit(
                symbol="GBPUSD", side="SELL", closed_bar_timestamp=987,
                volume=0.02, stop_loss=1.3, take_profit=1.2,
                order_type="SELL",
                submit=lambda: (calls.append("send") or "Order filled; ticket 456"),
            )
            self.assertTrue(won)
            self.assertEqual(calls, ["send"])
            self.assertIn("filled", action.lower())
            record = coordinator.order_state.get_order_state("GBPUSD", 987)
            self.assertEqual(record.state, "filled")
            self.assertEqual(record.broker_ticket, 456)
            coordinator.order_state.close()


if __name__ == "__main__":
    unittest.main()
