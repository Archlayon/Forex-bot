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
                        "IN", 0.1, 1.1, 0, 0, 0, 0, "EXPERT", 10, 11, 99, "Broker-Demo",
                    ),
                    DemoDeal(
                        2, timestamp_ms("2026-11-02T18:00:00"), "EURUSD", "SELL",
                        "OUT", 0.1, 1.11, 12, -1, 0, 0, "TP", 10, 12, 99, "Broker-Demo",
                    ),
                    DemoDeal(
                        3, timestamp_ms("2026-11-03T00:00:00"), "GBPUSD", "SELL",
                        "OUT", 0.1, 1.2, -4, 0, 0, 0, "SL", 20, 13, 99, "Broker-Demo",
                    ),
                    DemoDeal(
                        4, timestamp_ms("2026-12-01T00:00:00"), "GBPUSD", "SELL",
                        "OUT", 0.1, 1.2, 100, 0, 0, 0, "TP", 30, 14, 99, "Broker-Demo",
                    ),
                    DemoDeal(
                        5, timestamp_ms("2026-11-02T19:00:00"), "USDJPY", "SELL",
                        "OUT", 0.1, 1.2, 900, 0, 0, 0, "TP", 40, 15, 99, "Broker-Other",
                    ),
                )
            )

            self.assertEqual(
                journal.daily_pnl_for_month(
                    2026, 11, account_login=99, account_server="Broker-Demo"
                ),
                {2: 11.0, 3: -4.0},
            )

    def test_scoped_calendar_and_recent_reports_require_login_and_server(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            with self.assertRaises(TypeError):
                journal.daily_pnl_for_month(2026, 11)
            with self.assertRaises(TypeError):
                journal.daily_pnl_for_month(2026, 11, account_login=99)
            with self.assertRaises(TypeError):
                journal.daily_pnl_for_month(2026, 11, account_server="Broker-Demo")
            with self.assertRaises(TypeError):
                journal.recent_deals_for_account(99)
            with self.assertRaises(TypeError):
                journal.recent_deals_for_account(account_server="Broker-Demo")

    def test_month_pnl_rejects_invalid_month(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            with self.assertRaises(ValueError):
                journal.daily_pnl_for_month(
                    2026, 13, account_login=99, account_server="Broker-Demo"
                )

    def test_recent_deals_filter_by_account_and_start_time(self):
        with tempfile.TemporaryDirectory() as temporary:
            journal = DemoTradeJournal(Path(temporary) / "journal.sqlite3")
            journal.record_deals(
                (
                    DemoDeal(
                        1, timestamp_ms("2026-11-02T03:00:00"), "EURUSD", "BUY",
                        "IN", 0.1, 1.1, 0, 0, 0, 0, "EXPERT", 10, 11, 99, "Broker-Demo",
                    ),
                    DemoDeal(
                        2, timestamp_ms("2026-11-03T03:00:00"), "EURUSD", "SELL",
                        "OUT", 0.1, 1.11, 12, 0, 0, 0, "TP", 10, 12, 99, "Broker-Demo",
                    ),
                    DemoDeal(
                        3, timestamp_ms("2026-11-03T03:00:00"), "GBPUSD", "SELL",
                        "OUT", 0.1, 1.2, 20, 0, 0, 0, "TP", 20, 13, 100, "Broker-Demo",
                    ),
                    DemoDeal(
                        4, timestamp_ms("2026-11-03T03:00:00"), "USDJPY", "SELL",
                        "OUT", 0.1, 1.2, 900, 0, 0, 0, "TP", 30, 14, 99, "Broker-Other",
                    ),
                )
            )

            recent = journal.recent_deals_for_account(
                account_login=99,
                account_server="Broker-Demo",
                since_timestamp=int(
                    datetime(2026, 11, 3, tzinfo=timezone.utc).timestamp()
                ),
            )

            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0].symbol, "EURUSD")
            self.assertEqual(recent[0].pnl, 12)


class SignalLogTests(unittest.TestCase):
    def test_signal_log_writes_structured_fields_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "journal.sqlite3"
            journal = DemoTradeJournal(path)
            journal.record_signal_log(
                symbol="EURUSD",
                timestamp=1_700_000_000,
                signal="BUY",
                reason="M5 UP crossover",
                action="entry evaluation",
            )
            with journal._connect() as connection:
                rows = connection.execute(
                    "SELECT kind, symbol, side, signal, challenge, action, details FROM journal_events WHERE kind = 'signal_log'"
                ).fetchall()
            self.assertEqual(len(rows), 1)
            kind, symbol, side, signal, challenge, action, details = rows[0]
            self.assertEqual(kind, "signal_log")
            self.assertEqual(symbol, "EURUSD")
            self.assertEqual(side, "")
            self.assertEqual(signal, "BUY")
            self.assertEqual(challenge, "M5 UP crossover")
            self.assertEqual(action, "entry evaluation")
            self.assertEqual(details, "")

    def test_signal_log_never_stores_raw_llm_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "journal.sqlite3"
            journal = DemoTradeJournal(path)
            journal.record_signal_log(
                symbol="EURUSD",
                timestamp=1_700_000_000,
                signal="WAIT",
                reason="No aligned multi-timeframe entry signal",
                action="No action.",
            )
            with journal._connect() as connection:
                rows = connection.execute(
                    "SELECT signal, challenge, action, details FROM journal_events WHERE kind = 'signal_log'"
                ).fetchall()
            self.assertEqual(len(rows), 1)
            signal, challenge, action, details = rows[0]
            self.assertNotIn("headline", signal.lower())
            self.assertNotIn("headline", challenge.lower())
            self.assertNotIn("headline", action.lower())
            self.assertNotIn("LLM", challenge)
            self.assertNotIn("LLM", action)


if __name__ == "__main__":
    unittest.main()
