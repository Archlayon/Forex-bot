import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from desk_journal import DemoTradeJournal
from desk_kill_switch import PortfolioKillSwitch
from mt5_demo import DemoDeal


class KillSwitchResetWatermarkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.journal_path = self.root / "journal.sqlite3"
        self.state_path = self.root / "kill-switch.json"
        self.journal = DemoTradeJournal(self.journal_path)
        self.switch = PortfolioKillSwitch(self.state_path)
        self.switch.status.loss_threshold = 2
        self.switch.save()

    def add_closed_position(self, position_id: int, net: float, timestamp: int | None = None, account_server: str | None = "Broker-A"):
        if timestamp is None:
            timestamp = int(time.time()) + 5
        common = dict(
            symbol="EURUSD",
            side="BUY",
            volume=0.1,
            price=1.1,
            commission=0.0,
            swap=0.0,
            fee=0.0,
            reason="fixture",
            position_id=position_id,
            account_login=77,
            account_server=account_server,
        )
        self.journal.record_deals(
            (
                DemoDeal(
                    ticket=position_id * 10,
                    timestamp=timestamp * 1000,
                    entry="IN",
                    profit=0.0,
                    order_ticket=position_id * 10,
                    **common,
                ),
                DemoDeal(
                    ticket=position_id * 10 + 1,
                    timestamp=timestamp * 1000,
                    entry="OUT",
                    profit=net,
                    order_ticket=position_id * 10 + 1,
                    **common,
                ),
            )
        )


    def add_partial_position(self, position_id: int, net: float, close_msc: int):
        common = dict(
            symbol="EURUSD",
            side="BUY",
            volume=0.05,
            price=1.1,
            commission=0.0,
            swap=0.0,
            fee=0.0,
            reason="fixture",
            position_id=position_id,
            account_login=77,
            account_server="Broker-A",
        )
        self.journal.record_deals((
            DemoDeal(ticket=position_id * 10, timestamp=close_msc - 2_000,
                     entry="IN", profit=0.0, order_ticket=position_id * 10,
                     volume=0.1, **{k: v for k, v in common.items() if k != "volume"}),
            DemoDeal(ticket=position_id * 10 + 1, timestamp=close_msc - 1,
                     entry="OUT", profit=net * 0.4, order_ticket=position_id * 10 + 1,
                     **common),
            DemoDeal(ticket=position_id * 10 + 2, timestamp=close_msc,
                     entry="OUT", profit=net * 0.6, order_ticket=position_id * 10 + 2,
                     **common),
        ))

    def add_exit_without_entry(self, position_id: int, net: float, close_msc: int):
        self.journal.record_deals((
            DemoDeal(
                ticket=position_id * 10 + 1,
                timestamp=close_msc,
                entry="OUT",
                symbol="EURUSD",
                side="BUY",
                volume=0.1,
                price=1.1,
                profit=net,
                commission=0.0,
                swap=0.0,
                fee=0.0,
                reason="fixture: entry outside synchronized history",
                order_ticket=position_id * 10 + 1,
                position_id=position_id,
                account_login=77,
            account_server="Broker-A",
            ),
        ))

    def test_legacy_unscoped_history_cannot_be_reset_away(self):
        self.add_closed_position(9, -1.0, account_server=None)
        self.switch.status.loss_stopped = True
        self.switch.save()
        with self.assertRaisesRegex(RuntimeError, "Unscoped"):
            self.switch.reset(self.journal, 77, "Broker-A")
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))
        self.assertTrue(PortfolioKillSwitch(self.state_path).is_stopped(self.journal, 77, "Broker-A"))

    def test_existing_reset_fence_cannot_hide_unscoped_history(self):
        self.switch.reset(self.journal, 77, "Broker-A")
        self.add_closed_position(9, -1.0, account_server=None)
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))
        self.assertTrue(PortfolioKillSwitch(self.state_path).is_stopped(self.journal, 77, "Broker-A"))

    def test_prior_losses_stay_cleared_after_reset_and_restart_but_new_streak_counts(self):
        self.add_closed_position(10, -1.0)
        self.add_closed_position(11, -1.0)
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))

        self.switch.reset(self.journal, 77, "Broker-A")
        self.assertFalse(self.switch.is_stopped(self.journal, 77, "Broker-A"))
        restarted = PortfolioKillSwitch(self.state_path)
        self.assertFalse(restarted.is_stopped(self.journal, 77, "Broker-A"))

        # Same-second close timestamps still count because the fence is journal
        # event ID based, not a coarse wall-clock timestamp.
        self.add_closed_position(12, -1.0, timestamp=int(time.time()) + 5)
        self.assertFalse(restarted.is_stopped(self.journal, 77, "Broker-A"))
        restarted = PortfolioKillSwitch(self.state_path)
        self.assertFalse(restarted.is_stopped(self.journal, 77, "Broker-A"))
        self.add_closed_position(13, -1.0, timestamp=int(time.time()) + 5)
        self.assertTrue(restarted.is_stopped(self.journal, 77, "Broker-A"))
        self.assertTrue(PortfolioKillSwitch(self.state_path).is_stopped())

    def test_same_second_closes_use_millisecond_time_not_position_id_or_insert_order(self):
        base_msc = 1_735_000_000_000
        chronology = (
            (900, -1.0, base_msc + 1),  # oldest loss, highest position ID
            (1, 1.0, base_msc + 10),    # middle win
            (100, -1.0, base_msc + 20), # newest loss
        )
        for index, ordered in enumerate((chronology, tuple(reversed(chronology)))):
            with self.subTest(insert_order=index):
                journal = DemoTradeJournal(self.root / f"order-{index}.sqlite3")
                self.journal = journal
                for position_id, pnl, close_msc in ordered:
                    self.add_partial_position(position_id, pnl, close_msc)
                # Newest loss is followed by a win; the true streak is one,
                # despite reverse position IDs and several partial exits.
                self.assertEqual(journal.consecutive_losses(77, "Broker-A", limit=5), 1)
        self.journal = DemoTradeJournal(self.journal_path)

    def test_same_login_deals_are_isolated_by_server_and_deduplicated_per_server(self):
        self.add_closed_position(800, -1.0, account_server="Broker-A")
        self.add_closed_position(800, 1.0, account_server="Broker-B")
        self.assertEqual(self.journal.consecutive_losses(77, "Broker-A"), 1)
        self.assertEqual(self.journal.consecutive_losses(77, "Broker-B"), 0)

    def test_legacy_schema_migration_drops_login_only_unique_index(self):
        self.add_closed_position(802, -1.0, account_server=None)
        with self.journal._connect() as connection:
            connection.execute("DROP INDEX journal_events_account_server_ticket")
            connection.execute("ALTER TABLE journal_events DROP COLUMN account_server")
            connection.execute(
                "CREATE UNIQUE INDEX journal_events_account_ticket "
                "ON journal_events(account_login, ticket) "
                "WHERE kind = 'deal' AND ticket IS NOT NULL"
            )
        migrated = DemoTradeJournal(self.journal_path)
        with migrated._connect() as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(journal_events)")}
            indexes = {row[1] for row in connection.execute("PRAGMA index_list(journal_events)")}
        self.assertIn("account_server", columns)
        self.assertNotIn("journal_events_account_ticket", indexes)
        self.assertIn("journal_events_account_server_ticket", indexes)
        with self.assertRaisesRegex(RuntimeError, "attribution is unknown"):
            migrated.consecutive_losses(77, "Broker-A")

    def test_unknown_legacy_server_history_blocks_streak_query(self):
        self.add_closed_position(801, -1.0, account_server=None)
        with self.assertRaisesRegex(RuntimeError, "attribution is unknown"):
            self.journal.consecutive_losses(77, "Broker-A")

    def test_late_historical_close_is_ignored_but_post_reset_close_counts(self):
        self.switch.reset(self.journal, 77, "Broker-A")
        fence = self.switch.status.reset_watermark["reset_at_msc"]
        self.add_partial_position(501, -1.0, fence - 1)
        self.assertFalse(self.switch.is_stopped(self.journal, 77, "Broker-A"))
        self.assertEqual(self.journal.consecutive_losses_after(
            77, "Broker-A", self.switch.status.reset_watermark, limit=2
        ), 0)
        self.add_partial_position(502, -1.0, fence + 1)
        self.assertFalse(self.switch.is_stopped(self.journal, 77, "Broker-A"))
        self.add_partial_position(503, -1.0, fence + 2)
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))

    def test_close_on_exact_reset_millisecond_fails_closed_as_ambiguous(self):
        self.switch.reset(self.journal, 77, "Broker-A")
        fence = self.switch.status.reset_watermark["reset_at_msc"]
        self.add_partial_position(601, -1.0, fence)
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))

    def test_post_reset_losing_exit_without_old_entry_fails_closed(self):
        self.switch.reset(self.journal, 77, "Broker-A")
        fence = self.switch.status.reset_watermark["reset_at_msc"]
        # Simulate the 365-day sync omitting an older opening deal while a
        # losing close arrives in current history.
        self.add_exit_without_entry(710, -1.0, fence + 10)
        with self.assertRaisesRegex(RuntimeError, "incomplete entry history"):
            self.journal.consecutive_losses_after(
                77, "Broker-A", self.switch.status.reset_watermark, limit=2
            )
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))

    def test_same_millisecond_post_reset_closes_fail_closed(self):
        self.switch.reset(self.journal, 77, "Broker-A")
        close_msc = self.switch.status.reset_watermark["reset_at_msc"] + 100
        self.add_partial_position(720, -1.0, close_msc)
        self.add_partial_position(721, 1.0, close_msc)
        with self.assertRaisesRegex(RuntimeError, "same millisecond"):
            self.journal.consecutive_losses_after(
                77, "Broker-A", self.switch.status.reset_watermark, limit=2
            )
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))

    def test_journal_exception_blocks_without_escaping(self):
        self.switch.reset(self.journal, 77, "Broker-A")
        with mock.patch.object(
            self.journal,
            "consecutive_losses_after",
            side_effect=RuntimeError("simulated journal read failure"),
        ):
            self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))

    def test_watermark_is_account_scoped(self):
        self.switch.reset(self.journal, 77, "Broker-A")
        self.assertTrue(self.switch.is_stopped(self.journal, 88, "Broker-A"))
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-B"))

    def test_recreated_journal_fails_closed(self):
        self.add_closed_position(20, -1.0)
        self.switch.reset(self.journal, 77, "Broker-A")
        self.journal_path.unlink()
        replacement = DemoTradeJournal(self.journal_path)
        self.assertTrue(self.switch.is_stopped(replacement, 77))

    def test_truncated_journal_fails_closed(self):
        self.add_closed_position(30, -1.0)
        self.switch.reset(self.journal, 77, "Broker-A")
        with self.journal._connect() as connection:
            connection.execute("DELETE FROM journal_events")
        self.assertTrue(self.switch.is_stopped(self.journal, 77, "Broker-A"))

    def test_failed_reset_watermark_persistence_keeps_old_latch(self):
        self.switch.status.loss_stopped = True
        self.switch.save()
        old_watermark = self.switch.status.reset_watermark
        original = self.switch.save

        def fail_save():
            raise OSError("simulated watermark write failure")

        self.switch.save = fail_save
        with self.assertRaisesRegex(OSError, "simulated watermark write failure"):
            self.switch.reset(self.journal, 77, "Broker-A")
        self.switch.save = original
        self.assertTrue(self.switch.status.loss_stopped)
        self.assertEqual(self.switch.status.reset_watermark, old_watermark)
        self.assertTrue(PortfolioKillSwitch(self.state_path).is_stopped())

    def test_reset_without_journal_fence_is_refused_and_entries_stay_blocked(self):
        self.switch.status.loss_stopped = True
        self.switch.save()
        with self.assertRaisesRegex(RuntimeError, "requires a verified journal"):
            self.switch.reset()
        self.assertTrue(self.switch.is_stopped())
        # Missing journal data after a fenced reset is also fail-closed.
        self.switch.reset(self.journal, 77, "Broker-A")
        self.assertTrue(self.switch.is_stopped())
        self.assertFalse(self.switch.is_stopped(self.journal, 77, "Broker-A"))

    def test_corrupt_watermark_fails_closed(self):
        self.state_path.write_text(
            '{"loss_stopped": false, "reset_watermark": {"account_login": 77}}',
            encoding="utf-8",
        )
        self.assertTrue(PortfolioKillSwitch(self.state_path).is_stopped())

    def test_whitespace_journal_identity_cannot_clear_or_validate_reset_fence(self):
        with self.journal._connect() as connection:
            connection.execute(
                "UPDATE journal_metadata SET value = '   ' WHERE key = 'journal_id'"
            )

        self.switch.status.loss_stopped = True
        self.switch.save()
        with self.assertRaisesRegex(RuntimeError, "Journal identity is unavailable"):
            self.switch.reset(self.journal, 77, "Broker-A")
        self.assertTrue(self.switch.status.loss_stopped)
        self.assertIsNone(self.switch.status.reset_watermark)

        malformed = {
            "account_login": 77,
            "account_server": "Broker-A",
            "journal_id": "   ",
            "event_id": 0,
            "reset_at_msc": time.time_ns() // 1_000_000,
        }
        with self.assertRaisesRegex(ValueError, "no journal identity"):
            self.journal.consecutive_losses_after(77, "Broker-A", malformed)

        self.state_path.write_text(
            '{"loss_stopped": false, "reset_watermark": '
            '{"account_login": 77, "account_server": "Broker-A", '
            '"journal_id": "   ", "event_id": 0, '
            '"reset_at_msc": 1800000000000}}',
            encoding="utf-8",
        )
        self.assertTrue(PortfolioKillSwitch(self.state_path).is_stopped())


if __name__ == "__main__":
    unittest.main()
