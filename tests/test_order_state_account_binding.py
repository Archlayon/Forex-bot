from __future__ import annotations

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from desk_order_state import DemoOrderStateStore


class OrderStateAccountBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.journal = Path(self.temporary.name) / "journal.sqlite3"
        self.store = DemoOrderStateStore(self.journal)

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def _reserve(self, *, bar: int = 123456, **scope):
        return self.store.reserve_order_attempt(
            symbol="EURUSD",
            side="BUY",
            closed_bar_timestamp=bar,
            volume=0.1,
            stop_loss=1.09,
            take_profit=1.12,
            **scope,
        )

    def test_complete_scope_is_persisted_and_server_is_trimmed(self) -> None:
        result = self._reserve(
            account_login=77,
            account_server=" Practice-A ",
            account_trade_mode=0,
        )
        record = self.store.get_order_state("EURUSD", 123456)
        self.assertTrue(result.acquired)
        self.assertEqual(record.account_login, 77)
        self.assertEqual(record.account_server, "Practice-A")
        self.assertEqual(record.account_trade_mode, 0)
        self.assertTrue(record.account_scoped)
        self.assertFalse(record.account_scope_is_legacy)
        self.assertIsInstance(record.correlation_id, str)
        self.assertTrue(record.correlation_id)

    def test_same_bar_on_other_server_cannot_replace_or_reuse_reservation(self) -> None:
        first = self._reserve(
            account_login=77,
            account_server="Practice-A",
            account_trade_mode=0,
        )
        second = self._reserve(
            account_login=77,
            account_server="Practice-B",
            account_trade_mode=0,
        )
        self.assertTrue(first.acquired)
        self.assertFalse(second.acquired)
        self.assertIsNone(second.owner_token)
        self.assertEqual(second.record.account_server, "Practice-A")
        self.assertEqual(second.record.correlation_id, first.record.correlation_id)
        self.assertEqual(len(self.store.unresolved_order_attempts()), 1)

    def test_concurrent_account_reservations_have_one_durable_winner(self) -> None:
        stores = [DemoOrderStateStore(self.journal) for _ in range(6)]
        identities = [
            (77 + index, f"Practice-{index}", index % 3)
            for index in range(len(stores))
        ]

        def reserve(item):
            store, identity = item
            login, server, trade_mode = identity
            return store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=123456,
                volume=0.1, stop_loss=1.09, take_profit=1.12,
                account_login=login, account_server=server,
                account_trade_mode=trade_mode,
            )

        try:
            with ThreadPoolExecutor(max_workers=len(stores)) as executor:
                results = list(executor.map(reserve, zip(stores, identities)))
            winners = [result for result in results if result.acquired]
            self.assertEqual(len(winners), 1)
            persisted = self.store.get_order_state("EURUSD", 123456)
            self.assertIn(
                (persisted.account_login, persisted.account_server, persisted.account_trade_mode),
                identities,
            )
            self.assertTrue(persisted.correlation_id)
            self.assertTrue(all(result.record == persisted for result in results))
        finally:
            for store in stores:
                store.close()

    def test_correlation_id_survives_restart_and_is_not_scope_or_broker_claim(self) -> None:
        result = self._reserve(
            account_login=77,
            account_server="Practice-A",
            account_trade_mode=0,
        )
        correlation_id = result.record.correlation_id
        self.store.close()
        restarted = DemoOrderStateStore(self.journal)
        try:
            record = restarted.get_order_state("EURUSD", 123456)
            self.assertEqual(record.correlation_id, correlation_id)
            self.assertEqual(record.account_server, "Practice-A")
            self.assertIsNone(record.broker_ticket)
        finally:
            restarted.close()

    def test_legacy_reservation_remains_globally_unique_and_unscoped(self) -> None:
        first = self._reserve()
        second = self._reserve(
            account_login=77,
            account_server="Practice-A",
            account_trade_mode=0,
        )
        self.assertTrue(first.acquired)
        self.assertFalse(second.acquired)
        self.assertTrue(first.record.account_scope_is_legacy)
        self.assertFalse(first.record.account_scoped)
        self.assertIsNone(first.record.account_login)
        self.assertIsNone(first.record.account_server)
        self.assertIsNone(first.record.account_trade_mode)
        self.assertEqual(second.record.correlation_id, first.record.correlation_id)

    def test_account_binding_requires_all_valid_fields(self) -> None:
        invalid = (
            {"account_login": 77},
            {"account_login": True, "account_server": "A", "account_trade_mode": 0},
            {"account_login": 0, "account_server": "A", "account_trade_mode": 0},
            {"account_login": 77, "account_server": "   ", "account_trade_mode": 0},
            {"account_login": 77, "account_server": "A", "account_trade_mode": False},
            {"account_login": 77, "account_server": "A", "account_trade_mode": 0.0},
        )
        for scope in invalid:
            with self.subTest(scope=scope):
                with self.assertRaises(ValueError):
                    self._reserve(bar=200000 + len(str(scope)), **scope)
        self.assertEqual(self.store.unresolved_order_attempts(), ())

    def test_old_database_migration_preserves_rows_and_leaves_scope_null(self) -> None:
        self.store.close()
        db_path = self.journal.parent / "desk_order_state.sqlite3"
        # Replace the initialized fixture with a representative pre-binding DB.
        for suffix in ("", ".identity", "-wal", "-shm"):
            path = Path(str(db_path) + suffix)
            if path.exists():
                path.unlink()
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                """CREATE TABLE order_state (
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    closed_bar_timestamp INTEGER NOT NULL,
                    order_attempted_at INTEGER NOT NULL,
                    order_type TEXT NOT NULL,
                    volume REAL NOT NULL,
                    stop_loss REAL,
                    take_profit REAL,
                    broker_ticket INTEGER,
                    magic_number INTEGER,
                    comment TEXT,
                    state TEXT NOT NULL DEFAULT 'submitted',
                    updated_at INTEGER,
                    PRIMARY KEY (symbol, closed_bar_timestamp)
                )"""
            )
            connection.execute(
                """INSERT INTO order_state
                    (symbol, side, closed_bar_timestamp, order_attempted_at,
                     order_type, volume, stop_loss, take_profit, state, updated_at)
                    VALUES ('EURUSD', 'BUY', 456789, 1700000000,
                            'BUY', 0.1, 1.09, 1.12, 'submitted', 1700000000)"""
            )
        migrated = DemoOrderStateStore(self.journal)
        try:
            record = migrated.get_order_state("EURUSD", 456789)
            self.assertEqual(record.volume, 0.1)
            self.assertEqual(record.order_attempted_at, 1700000000)
            self.assertTrue(record.account_scope_is_legacy)
            self.assertFalse(record.account_scoped)
            self.assertIsNone(record.account_login)
            self.assertIsNone(record.account_server)
            self.assertIsNone(record.account_trade_mode)
            self.assertIsNone(record.correlation_id)
            # Old global symbol/bar uniqueness is preserved after migration.
            denied = migrated.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=456789,
                volume=0.1, stop_loss=1.09, take_profit=1.12,
                account_login=77, account_server="Practice-A", account_trade_mode=0,
            )
            self.assertFalse(denied.acquired)
            self.assertTrue(denied.record.account_scope_is_legacy)
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
