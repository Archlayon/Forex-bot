import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from desk_journal import DemoTradeJournal
from mt5_demo import DemoDeal


def timestamp_ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


class DailyJournalTests(unittest.TestCase):
    def test_daily_notes_persist_update_and_clear(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "journal.sqlite3"
            journal = DemoTradeJournal(path)

            journal.save_daily_note("2026-11-01", "Followed the plan.")
            self.assertEqual(DemoTradeJournal(path).daily_note("2026-11-01"), "Followed the plan.")

            journal.save_daily_note("2026-11-01", "Waited for confirmation.")
            self.assertEqual(journal.daily_note("2026-11-01"), "Waited for confirmation.")

            journal.save_daily_note("2026-11-01", " \n ")
            self.assertEqual(journal.daily_note("2026-11-01"), "")

    def test_daily_notes_validate_date_and_text_length(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")

            with self.assertRaises(ValueError):
                journal.daily_note("2026-2-1")
            with self.assertRaises(ValueError):
                journal.save_daily_note("2026-11-01", "x" * 20_001)

    def test_month_pnl_groups_realized_closes_by_utc_day(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            journal.record_deals(
                (
                    DemoDeal(
                        1, timestamp_ms("2026-11-02T03:00:00"), "EURUSD", "BUY",
                        "IN", 0.1, 1.1, 0, 0, 0, 0, "EXPERT", 10, 11, 99,
                    ),
                    DemoDeal(
                        2, timestamp_ms("2026-11-02T18:00:00"), "EURUSD", "SELL",
                        "OUT", 0.1, 1.11, 12, -1, 0, 0, "TP", 10, 12, 99,
                    ),
                    DemoDeal(
                        3, timestamp_ms("2026-11-03T00:00:00"), "GBPUSD", "SELL",
                        "OUT", 0.1, 1.2, -4, 0, 0, 0, "SL", 20, 13, 99,
                    ),
                    DemoDeal(
                        4, timestamp_ms("2026-12-01T00:00:00"), "GBPUSD", "SELL",
                        "OUT", 0.1, 1.2, 100, 0, 0, 0, "TP", 30, 14, 99,
                    ),
                )
            )

            self.assertEqual(journal.daily_pnl_for_month(2026, 11), {2: 11.0, 3: -4.0})

    def test_month_pnl_rejects_invalid_month(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            with self.assertRaises(ValueError):
                journal.daily_pnl_for_month(2026, 13)

    def test_recent_deals_filter_by_account_and_start_time(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            journal.record_deals(
                (
                    DemoDeal(
                        1, timestamp_ms("2026-11-02T03:00:00"), "EURUSD", "BUY",
                        "IN", 0.1, 1.1, 0, 0, 0, 0, "EXPERT", 10, 11, 99,
                    ),
                    DemoDeal(
                        2, timestamp_ms("2026-11-03T03:00:00"), "EURUSD", "SELL",
                        "OUT", 0.1, 1.11, 12, 0, 0, 0, "TP", 10, 12, 99,
                    ),
                    DemoDeal(
                        3, timestamp_ms("2026-11-03T03:00:00"), "GBPUSD", "SELL",
                        "OUT", 0.1, 1.2, 20, 0, 0, 0, "TP", 20, 13, 100,
                    ),
                )
            )

            recent = journal.recent_deals_for_account(
                99,
                since_timestamp=int(
                    datetime(2026, 11, 3, tzinfo=timezone.utc).timestamp()
                ),
            )

            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0].symbol, "EURUSD")
            self.assertEqual(recent[0].pnl, 12)


if __name__ == "__main__":
    unittest.main()
