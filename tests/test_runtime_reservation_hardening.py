"""Offline regression coverage for in-flight reservation safety."""
from __future__ import annotations

import multiprocessing
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator
from mt5_demo import AccountSnapshot, BrokerSnapshot, DemoDeal


def _coordinator(db_path: str) -> DeskAgentCoordinator:
    coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
    coordinator.order_state = DemoOrderStateStore(Path(db_path))
    coordinator._orders_attempted_bars = set()
    return coordinator


def _gated_submission(db_path, entered, release, results):
    coordinator = _coordinator(db_path)

    def submit():
        entered.set()
        if not release.wait(20):
            raise TimeoutError("submit gate timed out")
        return "MT5 rejected the order: offline test refusal (retcode 10006)."

    try:
        results.put(coordinator._reserve_and_submit(
            symbol="EURUSD", side="BUY", closed_bar_timestamp=515,
            volume=0.01, stop_loss=1.09, take_profit=1.12,
            order_type="BUY", submit=submit,
        ))
    finally:
        coordinator.order_state.close()


def _reconcile_matching_deal(db_path, entered, results):
    coordinator = _coordinator(db_path)
    broker = BrokerSnapshot(
        account=AccountSnapshot(
            balance=10_000.0, equity=10_000.0, trade_mode=0,
            currency="USD", login=777,
        ),
        pairs=(),
    )
    now_msc = int(time.time() * 1000)
    deal = DemoDeal(
        ticket=61, timestamp=now_msc, symbol="EURUSD", side="BUY",
        entry="IN", volume=0.01, price=1.1, profit=0.0,
        commission=0.0, swap=0.0, fee=0.0, reason="CLIENT",
        position_id=61, order_ticket=61, account_login=777,
    )
    entered.set()
    try:
        results.put(coordinator._reconcile_unresolved_order_attempts(broker, (deal,)))
    finally:
        coordinator.order_state.close()


def _crash_inside_submit(db_path, entered):
    coordinator = _coordinator(db_path)

    def crash_after_submit_begins():
        entered.set()
        os._exit(74)

    coordinator._reserve_and_submit(
        symbol="USDJPY", side="SELL", closed_bar_timestamp=616,
        volume=0.02, stop_loss=151.0, take_profit=149.0,
        order_type="SELL", submit=crash_after_submit_begins,
    )


class RuntimeReservationHardeningTests(unittest.TestCase):
    def test_reconciliation_waits_for_live_submit_and_cannot_overwrite_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "journal.sqlite3")
            ctx = multiprocessing.get_context("spawn")
            submit_entered, release_submit = ctx.Event(), ctx.Event()
            reconcile_entered = ctx.Event()
            submit_results, reconcile_results = ctx.Queue(), ctx.Queue()
            submitter = ctx.Process(
                target=_gated_submission,
                args=(db_path, submit_entered, release_submit, submit_results),
            )
            reconciler = ctx.Process(
                target=_reconcile_matching_deal,
                args=(db_path, reconcile_entered, reconcile_results),
            )
            try:
                submitter.start()
                self.assertTrue(submit_entered.wait(15), "submission did not reach fake gateway")
                reconciler.start()
                self.assertTrue(reconcile_entered.wait(15), "reconciler did not start")
                time.sleep(0.2)
                self.assertTrue(reconciler.is_alive(), "reconciliation did not wait on in-flight submit")
                release_submit.set()
                submitter.join(20)
                reconciler.join(20)
                self.assertFalse(submitter.is_alive())
                self.assertFalse(reconciler.is_alive())
                self.assertEqual(submitter.exitcode, 0)
                self.assertEqual(reconciler.exitcode, 0)
                _, won = submit_results.get(timeout=3)
                self.assertTrue(won)
                store = DemoOrderStateStore(Path(db_path))
                try:
                    record = store.get_order_state("EURUSD", 515)
                    self.assertEqual(record.state, "rejected")
                    self.assertIsNone(record.broker_ticket)
                finally:
                    store.close()
            finally:
                release_submit.set()
                for process in (submitter, reconciler):
                    if process.is_alive():
                        process.terminate()
                        process.join(5)
                submit_results.close()
                reconcile_results.close()

    def test_process_death_during_submit_survives_restart_and_never_resubmits(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "journal.sqlite3")
            ctx = multiprocessing.get_context("spawn")
            entered = ctx.Event()
            worker = ctx.Process(target=_crash_inside_submit, args=(db_path, entered))
            worker.start()
            self.assertTrue(entered.wait(15), "fake submission was not reached")
            worker.join(15)
            self.assertFalse(worker.is_alive())
            self.assertEqual(worker.exitcode, 74)

            restarted = _coordinator(db_path)
            try:
                before = restarted.order_state.get_order_state("USDJPY", 616)
                self.assertEqual(before.state, "submitted")
                broker = BrokerSnapshot(
                    account=AccountSnapshot(
                        balance=10_000.0, equity=10_000.0, trade_mode=0,
                        currency="USD", login=777,
                    ),
                    pairs=(),
                )
                restarted._reconcile_unresolved_order_attempts(broker, ())
                self.assertEqual(
                    restarted.order_state.get_order_state("USDJPY", 616).state,
                    "unknown",
                )
                calls = []
                action, won = restarted._reserve_and_submit(
                    symbol="USDJPY", side="SELL", closed_bar_timestamp=616,
                    volume=0.02, stop_loss=151.0, take_profit=149.0,
                    order_type="SELL", submit=lambda: calls.append("send") or "SELL filled; ticket 9",
                )
                self.assertFalse(won)
                self.assertEqual(calls, [])
                self.assertIn("already", action.lower())
            finally:
                restarted.order_state.close()

    def test_text_results_do_not_promote_partial_or_negative_fill_to_filled(self):
        cases = (
            ("BUY EURUSD filled; ticket 41, volume 0.01", "filled", 41),
            ("PARTIALLY FILLED; ticket 42", "unknown", None),
            ("Order was not filled; ticket 43", "unknown", None),
            ("unfilled; ticket 44", "unknown", None),
            ("BLOCKED: pre-check rejected the order", "rejected", None),
            ("MT5 rejected the order: fake refusal", "rejected", None),
            ("MT5 order_send returned no result", "unknown", None),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, (text, expected_state, ticket) in enumerate(cases):
                with self.subTest(text=text):
                    coordinator = _coordinator(
                        str(Path(tmp) / f"journal-{index}.sqlite3")
                    )
                    try:
                        action, won = coordinator._reserve_and_submit(
                            symbol="EURUSD", side="BUY", closed_bar_timestamp=700 + index,
                            volume=0.01, stop_loss=1.09, take_profit=1.12,
                            order_type="BUY", submit=lambda value=text: value,
                        )
                        self.assertTrue(won)
                        self.assertEqual(action, text)
                        record = coordinator.order_state.get_order_state(
                            "EURUSD", 700 + index
                        )
                        self.assertEqual(record.state, expected_state)
                        self.assertEqual(record.broker_ticket, ticket)
                    finally:
                        coordinator.order_state.close()

    def test_legacy_sqlite_schema_migrates_without_granting_owner_capability(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "journal.sqlite3"
            state_db = journal.parent / "desk_order_state.sqlite3"
            connection = sqlite3.connect(state_db)
            connection.execute(
                """CREATE TABLE order_state (
                    symbol TEXT NOT NULL, side TEXT NOT NULL,
                    closed_bar_timestamp INTEGER NOT NULL,
                    order_attempted_at INTEGER NOT NULL, order_type TEXT NOT NULL,
                    volume REAL NOT NULL, stop_loss REAL, take_profit REAL,
                    broker_ticket INTEGER, magic_number INTEGER, comment TEXT,
                    state TEXT NOT NULL DEFAULT 'submitted', updated_at INTEGER,
                    PRIMARY KEY (symbol, closed_bar_timestamp)
                )"""
            )
            connection.execute(
                "INSERT INTO order_state VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("EURUSD", "BUY", 808, 1700000000, "BUY", 0.01, 1.09, 1.12,
                 None, None, None, "submitted", None),
            )
            connection.commit()
            connection.close()

            store = DemoOrderStateStore(journal)
            try:
                record = store.get_order_state("EURUSD", 808)
                self.assertEqual(record.state, "submitted")
                self.assertFalse(store.mark_order_filled(
                    symbol="EURUSD", closed_bar_timestamp=808, broker_ticket=99,
                ))
                # Connections are short-lived; check migration via a fresh handle.
                connection = sqlite3.connect(state_db)
                try:
                    columns = {
                        row[1] for row in connection.execute(
                            "PRAGMA table_info(order_state)"
                        ).fetchall()
                    }
                finally:
                    connection.close()
                self.assertIn("reservation_token", columns)
            finally:
                store.close()

    def test_reconciliation_rejects_late_or_ambiguous_economics_only_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            coordinator = _coordinator(str(Path(tmp) / "journal.sqlite3"))
            try:
                for symbol, bar in (("AUDUSD", 901), ("NZDUSD", 902), ("CADJPY", 903)):
                    coordinator.order_state.reserve_order_attempt(
                        symbol=symbol, side="BUY", closed_bar_timestamp=bar,
                        volume=0.01, stop_loss=0.65, take_profit=0.67,
                        order_type="BUY",
                    )
                broker = BrokerSnapshot(
                    account=AccountSnapshot(
                        balance=10_000.0, equity=10_000.0, trade_mode=0,
                        currency="USD", login=777,
                    ),
                    pairs=(),
                )
                late_record = coordinator.order_state.get_order_state("AUDUSD", 901)
                late = DemoDeal(
                    ticket=71, timestamp=(late_record.order_attempted_at + 121) * 1000,
                    symbol="AUDUSD", side="BUY", entry="IN", volume=0.01,
                    price=0.66, profit=0.0, commission=0.0, swap=0.0, fee=0.0,
                    reason="CLIENT", position_id=71, order_ticket=71,
                    account_login=777,
                )
                common = dict(
                    timestamp=int(time.time() * 1000), side="BUY", entry="IN",
                    volume=0.01, price=0.66, profit=0.0, commission=0.0,
                    swap=0.0, fee=0.0, reason="CLIENT", account_login=777,
                )
                ambiguous = (
                    DemoDeal(ticket=81, symbol="NZDUSD", position_id=81,
                             order_ticket=81, **common),
                    DemoDeal(ticket=82, symbol="NZDUSD", position_id=82,
                             order_ticket=82, **common),
                )
                positive_record = coordinator.order_state.get_order_state("CADJPY", 903)
                positive = DemoDeal(
                    ticket=91, timestamp=positive_record.order_attempted_at * 1000,
                    symbol="CADJPY", side="BUY", entry="IN", volume=0.01,
                    price=100.0, profit=0.0, commission=0.0, swap=0.0, fee=0.0,
                    reason="CLIENT", position_id=91, order_ticket=91,
                    account_login=777,
                )
                coordinator._reconcile_unresolved_order_attempts(
                    broker, (late, *ambiguous, positive)
                )
                late_after = coordinator.order_state.get_order_state("AUDUSD", 901)
                ambiguous_after = coordinator.order_state.get_order_state("NZDUSD", 902)
                positive_after = coordinator.order_state.get_order_state("CADJPY", 903)
                self.assertEqual(late_after.state, "unknown")
                self.assertIsNone(late_after.broker_ticket)
                self.assertEqual(ambiguous_after.state, "unknown")
                self.assertIsNone(ambiguous_after.broker_ticket)
                self.assertEqual(positive_after.state, "unknown")
                self.assertIsNone(positive_after.broker_ticket)
            finally:
                coordinator.order_state.close()


if __name__ == "__main__":
    unittest.main()
