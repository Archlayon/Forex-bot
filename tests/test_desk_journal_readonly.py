import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from desk_journal import DemoTradeJournal
from mt5_demo import DemoDeal


def timestamp_ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


class ReadOnlyJournalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "journal.sqlite3"

    def tearDown(self):
        self.temporary.cleanup()

    def _seed_journal(self):
        journal = DemoTradeJournal(self.path)
        journal.record_deals(
            (
                # Login 99, position 10: winner (IN + full OUT)
                DemoDeal(
                    1, timestamp_ms("2026-11-02T03:00:00"), "EURUSD", "BUY", "IN",
                    0.1, 1.1, 0, 0, 0, 0, "EXPERT", 10, 11, 99, "Broker-Demo",
                ),
                DemoDeal(
                    2, timestamp_ms("2026-11-02T18:00:00"), "EURUSD", "SELL", "OUT",
                    0.1, 1.11, 12, -1, 0, 0, "TP", 10, 12, 99, "Broker-Demo",
                ),
                # Login 99, position 20: loser (IN + full OUT)
                DemoDeal(
                    3, timestamp_ms("2026-11-03T03:00:00"), "GBPUSD", "BUY", "IN",
                    0.1, 1.2, 0, 0, 0, 0, "EXPERT", 20, 13, 99, "Broker-Demo",
                ),
                DemoDeal(
                    4, timestamp_ms("2026-11-03T18:00:00"), "GBPUSD", "SELL", "OUT",
                    0.1, 1.19, -4, 0, 0, 0, "SL", 20, 14, 99, "Broker-Demo",
                ),
                # Login 99, position 30: still open (IN only, no close)
                DemoDeal(
                    5, timestamp_ms("2026-11-04T03:00:00"), "EURUSD", "BUY", "IN",
                    0.1, 1.15, 0, 0, 0, 0, "EXPERT", 30, 15, 99, "Broker-Demo",
                ),
                # Login 100, position 40: partial close (0.2 IN, 0.1 OUT_BY)
                DemoDeal(
                    6, timestamp_ms("2026-11-04T03:00:00"), "EURUSD", "BUY", "IN",
                    0.2, 1.1, 0, 0, 0, 0, "EXPERT", 40, 16, 100, "Broker-Demo",
                ),
                DemoDeal(
                    7, timestamp_ms("2026-11-04T18:00:00"), "EURUSD", "SELL", "OUT_BY",
                    0.1, 1.12, 2, -1, 0, 0, "MANUAL", 40, 17, 100, "Broker-Demo",
                ),
            )
        )

    def test_read_only_constructor_skips_init_writes(self):
        self._seed_journal()
        read_only = DemoTradeJournal(self.path, read_only=True)
        logins = read_only.account_logins()
        self.assertEqual(logins, [(99, "Broker-Demo"), (100, "Broker-Demo")])

    def test_account_logins_returns_distinct_logins(self):
        self._seed_journal()
        journal = DemoTradeJournal(self.path)
        self.assertEqual(
            journal.account_logins(), [(99, "Broker-Demo"), (100, "Broker-Demo")]
        )

    def test_learning_report_by_account_winner_and_loser(self):
        self._seed_journal()
        journal = DemoTradeJournal(self.path, read_only=True)
        report = journal.learning_report(
            limit=1, account_login=99, account_server="Broker-Demo"
        )
        self.assertEqual(report.completed_trades, 2)
        self.assertEqual(report.wins, 1)
        self.assertEqual(report.losses, 1)
        self.assertEqual(report.breakeven, 0)
        # 12 profit - 1 commission on the winner, -4 on the loser = 7.0
        self.assertEqual(report.net_pnl, 7.0)

    def test_learning_report_partial_close_not_completed(self):
        self._seed_journal()
        journal = DemoTradeJournal(self.path, read_only=True)
        report = journal.learning_report(
            limit=1, account_login=100, account_server="Broker-Demo"
        )
        self.assertEqual(report.completed_trades, 0)
        self.assertEqual(report.wins, 0)
        self.assertEqual(report.losses, 0)
        self.assertEqual(report.breakeven, 0)
        self.assertEqual(report.net_pnl, 0.0)

    def test_open_position_not_completed(self):
        self._seed_journal()
        journal = DemoTradeJournal(self.path, read_only=True)
        report = journal.learning_report(
            limit=100, account_login=99, account_server="Broker-Demo"
        )
        symbols = {trade.symbol for trade in report.recent_trades}
        self.assertEqual(symbols, {"EURUSD", "GBPUSD"})

    def test_learning_report_rejects_missing_or_invalid_scope(self):
        journal = DemoTradeJournal(self.path, read_only=True)
        with self.assertRaises(TypeError):
            journal.learning_report(limit=1)
        with self.assertRaises(TypeError):
            journal.learning_report(limit=1, account_login=99)
        with self.assertRaises(TypeError):
            journal.learning_report(limit=1, account_server="Broker-Demo")
        with self.assertRaises(ValueError):
            journal.learning_report(limit=1, account_login=0, account_server="Broker-Demo")
        with self.assertRaises(ValueError):
            journal.learning_report(limit=1, account_login=-2, account_server="Broker-Demo")
        with self.assertRaises(ValueError):
            journal.learning_report(limit=1, account_login=99, account_server=" ")

    def test_legacy_rows_are_preserved_but_excluded_from_scoped_reports(self):
        # Build a pre-server-scoping journal with genuine historical records.
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                """CREATE TABLE journal_events (
                    id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL,
                    kind TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
                    ticket INTEGER, price REAL, volume REAL, pnl REAL,
                    signal TEXT NOT NULL, challenge TEXT NOT NULL,
                    action TEXT NOT NULL, details TEXT NOT NULL,
                    order_ticket INTEGER, position_id INTEGER,
                    account_login INTEGER
                )"""
            )
            connection.executemany(
                """INSERT INTO journal_events
                    (timestamp, kind, symbol, side, ticket, price, volume, pnl,
                     signal, challenge, action, details, order_ticket, position_id,
                     account_login)
                    VALUES (?, 'deal', 'EURUSD', ?, ?, 1.1, 0.1, ?, '', '', ?,
                            'legacy deal details', ?, 70, 99)""",
                [
                    (100, "BUY", 7001, 0.0, "MT5 deal IN", 7001),
                    (200, "SELL", 7002, 25.0, "MT5 deal OUT", 7002),
                ],
            )
        journal = DemoTradeJournal(self.path)
        journal.record_deals(
            (
                DemoDeal(
                    1, timestamp_ms("2026-11-02T03:00:00"), "GBPUSD", "BUY", "IN",
                    0.1, 1.2, 0, 0, 0, 0, "EXPERT", 80, 1, 99, "Broker-Demo",
                ),
                DemoDeal(
                    2, timestamp_ms("2026-11-02T18:00:00"), "GBPUSD", "SELL", "OUT",
                    0.1, 1.21, 7, 0, 0, 0, "TP", 80, 2, 99, "Broker-Demo",
                ),
            )
        )
        with journal._connect() as connection:
            legacy = connection.execute(
                """SELECT COUNT(*), SUM(pnl), COUNT(account_server)
                   FROM journal_events WHERE ticket IN (7001, 7002)"""
            ).fetchone()
        self.assertEqual(legacy, (2, 25.0, 0))

        journal = DemoTradeJournal(self.path, read_only=True)
        report = journal.learning_report(
            limit=10, account_login=99, account_server="Broker-Demo"
        )
        self.assertEqual(report.completed_trades, 1)
        self.assertEqual(report.net_pnl, 7.0)
        self.assertEqual([trade.position_id for trade in report.recent_trades], [80])
        self.assertEqual(journal.account_logins(), [(99, "Broker-Demo")])

    def test_empty_journal_returns_no_logins(self):
        DemoTradeJournal(self.path)  # create the file
        journal = DemoTradeJournal(self.path, read_only=True)
        self.assertEqual(journal.account_logins(), [])

    def test_missing_file_raises_sqlite_error(self):
        missing = Path(self.temporary.name) / "does_not_exist.sqlite3"
        self.assertFalse(missing.exists())
        journal = DemoTradeJournal(missing, read_only=True)
        with self.assertRaises(sqlite3.Error):
            journal.account_logins()
        self.assertFalse(missing.exists())

    def test_write_mode_still_commits(self):
        journal = DemoTradeJournal(self.path)
        journal.save_daily_note("2026-11-01", "test note")
        self.assertEqual(
            DemoTradeJournal(self.path).daily_note("2026-11-01"), "test note"
        )

    def test_write_methods_raise_on_read_only(self):
        DemoTradeJournal(self.path)  # create the file
        journal = DemoTradeJournal(self.path, read_only=True)
        with self.assertRaises(RuntimeError):
            journal.record_decision(
                symbol="EURUSD",
                side="BUY",
                signal="EXPERT",
                challenge="none",
                action="none",
                details="test",
            )
        with self.assertRaises(RuntimeError):
            journal.save_daily_note("2026-11-01", "note")


if __name__ == "__main__":
    unittest.main()
