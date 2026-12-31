import tempfile
import unittest
from pathlib import Path
from unittest import mock

import desk_runtime
from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator
from mt5_demo import AccountSnapshot, BrokerSnapshot, DemoDeal


class AccountBoundReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.journal_path = Path(self.temp_dir.name) / "journal.json"
        self.account = AccountSnapshot(
            balance=1000.0,
            equity=1000.0,
            trade_mode=0,
            currency="USD",
            login=123456,
            server="Demo-Server-A",
        )

    def new_store(self):
        return DemoOrderStateStore(self.journal_path)

    def reserve_attempt(
        self,
        *,
        account_login=123456,
        account_server="Demo-Server-A",
        account_trade_mode=0,
        with_scope=True,
        broker_ticket=9001,
        deal_ticket=None,
        volume=1.0,
    ):
        store = self.new_store()
        kwargs = {}
        if with_scope:
            kwargs = {
                "account_login": account_login,
                "account_server": account_server,
                "account_trade_mode": account_trade_mode,
            }
        reservation = store.reserve_order_attempt(
            symbol="EURUSD",
            side="BUY",
            closed_bar_timestamp=1_900_000_000,
            volume=volume,
            stop_loss=1.0,
            take_profit=2.0,
            order_type="BUY",
            **kwargs,
        )
        self.assertTrue(reservation.acquired)
        store.mark_order_unknown(
            symbol="EURUSD",
            closed_bar_timestamp=1_900_000_000,
            reason="Simulated restart after submission.",
            reservation_token=reservation.owner_token,
            broker_ticket=broker_ticket,
            deal_ticket=deal_ticket,
        )
        store.close()
        # Reopen the real SQLite store to exercise restart persistence.
        restarted = self.new_store()
        self.addCleanup(restarted.close)
        return restarted

    @staticmethod
    def deal(
        *, ticket=501, order_ticket=9001, login=123456,
        server="Demo-Server-A", volume=1.0, side="BUY", symbol="EURUSD",
        magic=desk_runtime.DESK_MAGIC, entry="IN",
    ):
        return DemoDeal(
            ticket=ticket,
            timestamp=1,
            symbol=symbol,
            side=side,
            entry=entry,
            volume=volume,
            price=1.25,
            profit=0.0,
            commission=0.0,
            swap=0.0,
            fee=0.0,
            reason="expert",
            position_id=7001,
            order_ticket=order_ticket,
            account_login=login,
            account_server=server,
            magic_number=magic,
        )

    def reconcile(self, store, deals, account=None, pending=()):
        coordinator = object.__new__(DeskAgentCoordinator)
        coordinator.order_state = store
        return coordinator._reconcile_unresolved_order_attempts(
            BrokerSnapshot(account if account is not None else self.account, ()),
            tuple(deals),
            pending,
        )

    def state(self, store):
        return store.get_order_state("EURUSD", 1_900_000_000)

    def test_exact_ticket_and_account_match_reconciles_after_reopen(self):
        store = self.reserve_attempt()
        self.reconcile(store, [self.deal()])
        record = self.state(store)
        self.assertEqual(record.state, "filled")
        self.assertEqual(record.broker_ticket, 9001)
        self.assertEqual(record.account_login, 123456)
        self.assertEqual(record.account_server, "Demo-Server-A")
        self.assertEqual(record.account_trade_mode, 0)

    def test_account_login_server_and_mode_mismatches_remain_unresolved(self):
        variants = (
            AccountSnapshot(1000, 1000, 0, "USD", 654321, server="Demo-Server-A"),
            AccountSnapshot(1000, 1000, 0, "USD", 123456, server="Demo-Server-B"),
            AccountSnapshot(1000, 1000, 2, "USD", 123456, server="Demo-Server-A"),
        )
        for index, wrong_account in enumerate(variants):
            with self.subTest(account=wrong_account):
                self.journal_path = Path(self.temp_dir.name) / f"case-{index}" / "journal.json"
                store = self.reserve_attempt()
                self.reconcile(store, [self.deal()], account=wrong_account)
                self.assertNotEqual(self.state(store).state, "filled")
                self.assertEqual(self.state(store).account_server, "Demo-Server-A")

    def test_legacy_attempt_is_never_adopted_by_current_account(self):
        store = self.reserve_attempt(with_scope=False)
        self.reconcile(store, [self.deal()])
        record = self.state(store)
        self.assertNotEqual(record.state, "filled")
        self.assertIsNone(record.account_login)
        self.assertIsNone(record.account_server)
        self.assertIsNone(record.account_trade_mode)
        self.assertIn(record.state, {"unknown", "partial", "submitted"})

    def test_deal_server_contradiction_blocks_fill(self):
        store = self.reserve_attempt()
        self.reconcile(store, [self.deal(server="Demo-Server-B")])
        self.assertNotEqual(self.state(store).state, "filled")

    def test_malformed_deal_account_identity_blocks_fill(self):
        store = self.reserve_attempt()
        self.reconcile(store, [self.deal(login="123456")])
        self.assertNotEqual(self.state(store).state, "filled")

    def test_missing_deal_server_fails_closed(self):
        store = self.reserve_attempt()
        self.reconcile(store, [self.deal(server=None)])
        self.assertNotEqual(self.state(store).state, "filled")

    def test_boolean_current_account_login_fails_closed(self):
        store = self.reserve_attempt()
        invalid = AccountSnapshot(1000, 1000, 0, "USD", True, server="Demo-Server-A")
        self.reconcile(store, [self.deal()], account=invalid)
        self.assertNotEqual(self.state(store).state, "filled")

    def test_invalid_deal_volume_fails_closed_without_exception(self):
        store = self.reserve_attempt()
        for invalid_volume in ("1.0", True, float("nan"), 10 ** 1000):
            with self.subTest(volume=type(invalid_volume).__name__):
                self.reconcile(store, [self.deal(volume=invalid_volume)])
                self.assertNotEqual(self.state(store).state, "filled")

    def test_invalid_persisted_requested_volume_fails_closed(self):
        store = self.reserve_attempt()
        store._open_connection()
        store._conn.execute(
            "UPDATE order_state SET volume=? WHERE symbol=? AND closed_bar_timestamp=?",
            ("not-a-volume", "EURUSD", 1_900_000_000),
        )
        store._conn.commit()
        store.close()
        self.reconcile(store, [self.deal()])
        self.assertNotEqual(self.state(store).state, "filled")

    def test_same_ticket_on_two_durable_rows_blocks_both(self):
        store = self.reserve_attempt()
        other = store.reserve_order_attempt(
            symbol="GBPUSD", side="BUY", closed_bar_timestamp=1_900_000_001,
            volume=1.0, stop_loss=1.0, take_profit=2.0, order_type="BUY",
            account_login=123456, account_server="Demo-Server-A", account_trade_mode=0,
        )
        store.mark_order_unknown(
            symbol="GBPUSD", closed_bar_timestamp=1_900_000_001,
            reservation_token=other.owner_token, reason="same ticket collision",
            broker_ticket=9001,
        )
        store.close()
        restarted = self.new_store()
        self.addCleanup(restarted.close)
        self.reconcile(restarted, [self.deal()])
        self.assertNotEqual(self.state(restarted).state, "filled")
        self.assertNotEqual(
            restarted.get_order_state("GBPUSD", 1_900_000_001).state, "filled"
        )

    def test_ticket_claim_on_terminal_row_blocks_reconciliation(self):
        store = self.reserve_attempt()
        terminal = store.reserve_order_attempt(
            symbol="USDJPY", side="BUY", closed_bar_timestamp=1_900_000_002,
            volume=1.0, stop_loss=1.0, take_profit=2.0, order_type="BUY",
            account_login=123456, account_server="Demo-Server-A", account_trade_mode=0,
        )
        self.assertTrue(store.mark_order_filled(
            symbol="USDJPY", closed_bar_timestamp=1_900_000_002,
            broker_ticket=9001, reservation_token=terminal.owner_token,
        ))
        store.close()
        restarted = self.new_store()
        self.addCleanup(restarted.close)
        self.reconcile(restarted, [self.deal()])
        self.assertNotEqual(self.state(restarted).state, "filled")
        self.assertEqual(
            restarted.get_order_state("USDJPY", 1_900_000_002).state, "filled"
        )

    def test_duplicate_deal_ticket_is_not_double_counted(self):
        store = self.reserve_attempt(volume=2.0)
        duplicate = self.deal(volume=1.0)
        self.reconcile(store, [duplicate, duplicate])
        record = self.state(store)
        self.assertNotEqual(record.state, "filled")
        self.assertEqual(record.executed_volume, 1.0)

    def test_conflicting_duplicate_ticket_blocks_fill(self):
        store = self.reserve_attempt()
        self.reconcile(store, [self.deal(volume=1.0), self.deal(volume=0.5)])
        self.assertNotEqual(self.state(store).state, "filled")

    def test_conflicting_persisted_order_and_deal_tickets_block_fill(self):
        store = self.reserve_attempt(broker_ticket=9001, deal_ticket=777)
        self.reconcile(store, [self.deal(ticket=777, order_ticket=9002)])
        self.assertNotEqual(self.state(store).state, "filled")

    def test_no_persisted_ticket_means_no_guess_from_similar_deal(self):
        store = self.reserve_attempt(broker_ticket=None)
        self.reconcile(store, [self.deal()])
        self.assertNotEqual(self.state(store).state, "filled")

    def test_exact_deal_ticket_match_without_order_ticket_record_is_allowed(self):
        store = self.reserve_attempt(broker_ticket=None, deal_ticket=501)
        self.reconcile(store, [self.deal()])
        record = self.state(store)
        self.assertEqual(record.state, "filled")
        self.assertEqual(record.broker_ticket, 9001)

    def test_empty_history_does_not_infer_rejection(self):
        store = self.reserve_attempt()
        self.reconcile(store, [])
        self.assertEqual(self.state(store).state, "unknown")

    def test_missing_submit_identity_blocks_before_reservation_or_callback(self):
        store = self.new_store()
        coordinator = object.__new__(DeskAgentCoordinator)
        coordinator.order_state = store
        callback = mock.Mock(return_value="filled; ticket 1")
        # Test-only diagnostic bypass: exercise account validation below the
        # independent namespace interlock; production remains fail-closed.
        with (
            mock.patch.object(desk_runtime, "automatic_submission_stop", return_value=""),
            mock.patch.object(desk_runtime, "_STATE_NAMESPACE_INTEGRITY_PROVEN", True),
        ):
            result, won = coordinator._reserve_and_submit(
                symbol="EURUSD",
                side="BUY",
                closed_bar_timestamp=1_900_000_000,
                volume=1.0,
                stop_loss=1.0,
                take_profit=2.0,
                order_type="BUY",
                account_login=None,
                account_server="Demo-Server-A",
                account_trade_mode=0,
                submit=callback,
            )
        self.assertIn("verified account", result)
        self.assertFalse(won)
        callback.assert_not_called()
        self.assertIsNone(self.state(store))

    def test_source_safety_stop_still_blocks_valid_identity(self):
        store = self.new_store()
        coordinator = object.__new__(DeskAgentCoordinator)
        coordinator.order_state = store
        callback = mock.Mock(return_value="filled; ticket 1")
        result, won = coordinator._reserve_and_submit(
            symbol="EURUSD",
            side="BUY",
            closed_bar_timestamp=1_900_000_000,
            volume=1.0,
            stop_loss=1.0,
            take_profit=2.0,
            order_type="BUY",
            submit=callback,
        )
        self.assertIn("safety stop", result)
        self.assertFalse(won)
        callback.assert_not_called()
        self.assertIsNone(self.state(store))

    def test_complete_identity_is_persisted_before_callback(self):
        store = self.new_store()
        coordinator = object.__new__(DeskAgentCoordinator)
        coordinator.order_state = store
        coordinator._orders_attempted_bars = set()
        observed = {}

        def callback():
            record = store.get_order_state("EURUSD", 1_900_000_000)
            observed["identity"] = (
                record.account_login,
                record.account_server,
                record.account_trade_mode,
            )
            return "rejected: synthetic test only"

        # Test-only diagnostic bypass: exercise identity persistence below the
        # independent namespace interlock; production remains fail-closed.
        with (
            mock.patch.object(desk_runtime, "automatic_submission_stop", return_value=""),
            mock.patch.object(desk_runtime, "_STATE_NAMESPACE_INTEGRITY_PROVEN", True),
        ):
            _, won = coordinator._reserve_and_submit(
                symbol="EURUSD",
                side="BUY",
                closed_bar_timestamp=1_900_000_000,
                volume=1.0,
                stop_loss=1.0,
                take_profit=2.0,
                order_type="BUY",
                account_login=123456,
                account_server="Demo-Server-A",
                account_trade_mode=0,
                submit=callback,
            )
        self.assertTrue(won)
        self.assertEqual(observed["identity"], (123456, "Demo-Server-A", 0))


if __name__ == "__main__":
    unittest.main()
