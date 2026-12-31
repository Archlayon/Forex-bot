import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desk_agents import PairAnalysis
from desk_journal import DemoTradeJournal
from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator, _persist_order_result
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    DemoDeal,
    MT5DemoGateway,
    OrderReceipt,
    PairSnapshot,
    PendingOrder,
)


class PartialFillHandlingTests(unittest.TestCase):
    def setUp(self):
        self.symbol_info = SimpleNamespace(
            trade_tick_size=0.01,
            trade_tick_value_loss=10.0,
            trade_tick_value=10.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            digits=2,
            trade_stops_level=1,
            point=0.01,
            trade_exemode=2,
            filling_mode=2,
        )
        self.pair = PairSnapshot(
            "EURUSD", "EURUSD", (), 100.0, 100.01, 0.01,
            0.01, 10.0, 0.01, 10.0, 0.01, 2, 0.01, (),
        )
        self.analysis = PairAnalysis(
            "EURUSD", "BUY", 100.0, 1.09, 1.10, 45, 0.01, 0.1,
            "London", "test", ("H1: UP", "M15: UP", "M5: UP"),
        )

    def _fake_mt5(self, result):
        return SimpleNamespace(
            initialize=mock.Mock(return_value=True),
            account_info=mock.Mock(return_value=SimpleNamespace(trade_mode=0, equity=5000, login=77, server="Broker-Demo")),
            ACCOUNT_TRADE_MODE_DEMO=0,
            symbol_info=mock.Mock(return_value=self.symbol_info),
            symbol_info_tick=mock.Mock(return_value=SimpleNamespace(ask=100.0, bid=99.99, time=int(time.time()))),
            symbol_select=mock.Mock(return_value=True),
            positions_get=mock.Mock(return_value=()),
            TRADE_ACTION_DEAL=1,
            ORDER_TYPE_BUY=0,
            ORDER_TYPE_SELL=1,
            ORDER_TIME_GTC=0,
            ORDER_FILLING_FOK=0,
            ORDER_FILLING_IOC=1,
            ORDER_FILLING_RETURN=2,
            SYMBOL_FILLING_FOK=1,
            SYMBOL_FILLING_IOC=2,
            SYMBOL_TRADE_EXECUTION_REQUEST=0,
            SYMBOL_TRADE_EXECUTION_INSTANT=1,
            SYMBOL_TRADE_EXECUTION_MARKET=2,
            SYMBOL_TRADE_EXECUTION_EXCHANGE=3,
            TRADE_RETCODE_DONE=10009,
            TRADE_RETCODE_DONE_PARTIAL=10010,
            TRADE_RETCODE_REJECT=10006,
            TRADE_RETCODE_INVALID_VOLUME=10014,
            order_check=mock.Mock(return_value=SimpleNamespace(retcode=0, comment="ok")),
            order_send=mock.Mock(return_value=result),
            shutdown=mock.Mock(),
            last_error=mock.Mock(return_value=(10004, "fake transport failure")),
        )

    def _place_with(self, result):
        mt5 = self._fake_mt5(result)
        gateway = MT5DemoGateway()
        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
            status = gateway.place_demo_buy(
                self.pair, self.analysis, risk_percent=0.25, reward_risk=2
            )
        mt5.order_send.assert_called_once()
        return status


    def test_entry_requires_positive_login_and_nonblank_server(self):
        for login, server in ((0, "Broker-Demo"), (77, "  ")):
            mt5 = self._fake_mt5(SimpleNamespace(retcode=10009, order=7001, deal=8001, volume=0.12))
            mt5.account_info.return_value = SimpleNamespace(
                trade_mode=0, equity=5000, login=login, server=server
            )
            gateway = MT5DemoGateway()
            with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
                receipt = gateway.place_demo_buy(
                    self.pair, self.analysis, risk_percent=0.25, reward_risk=2
                )
            self.assertEqual(receipt.state, "not_sent")
            mt5.order_send.assert_not_called()

    def test_partial_fill_is_explicit_and_keeps_receipt_details(self):
        status = self._place_with(SimpleNamespace(
            retcode=10010, order=7001, deal=8001, volume=0.05,
            request_id=91, comment="partial execution",
        ))
        self.assertIn("partial fill unresolved", status)
        self.assertIn("order ticket 7001", status)
        self.assertIn("deal ticket 8001", status)
        self.assertIn("requested volume 0.12", status)
        self.assertIn("executed volume 0.05", status)
        self.assertIn("do not retry", status.lower())
        self.assertEqual(status.state, "partial")
        self.assertEqual(status.executed_volume, 0.05)
        self.assertEqual(status.requested_volume, 0.12)
        self.assertEqual(status.broker_ticket, 7001)
        self.assertEqual(status.deal_ticket, 8001)

    def test_reject_constant_only_marks_confirmed_zero_fill_rejected(self):
        status = self._place_with(SimpleNamespace(
            retcode=10006, order=0, deal=0, volume=0.0,
            request_id=92, comment="request rejected",
        ))
        self.assertTrue(status.startswith("ORDER REJECTED (zero fill confirmed):"))
        self.assertIn("retcode 10006", status)

    def test_terminal_invalid_volume_is_rejected_only_with_zero_fill_and_no_tickets(self):
        status = self._place_with(SimpleNamespace(
            retcode=10014, order=0, deal=0, volume=0.0,
            request_id=921, comment="invalid volume",
        ))
        self.assertEqual(status.state, "rejected")
        self.assertTrue(status.startswith("ORDER REJECTED (zero fill confirmed):"))

    def test_sender_exception_is_unknown_and_shutdown_cannot_override_receipt(self):
        mt5 = self._fake_mt5(None)
        mt5.order_send.side_effect = RuntimeError("fake sender error")
        gateway = MT5DemoGateway()
        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
            receipt = gateway.place_demo_buy(
                self.pair, self.analysis, risk_percent=0.25, reward_risk=2
            )
        self.assertEqual(receipt.state, "unknown")
        self.assertIn("after order_send", receipt)

        mt5 = self._fake_mt5(SimpleNamespace(
            retcode=10009, order=7004, deal=8004, volume=0.12,
            request_id=94, comment="done",
        ))
        mt5.shutdown.side_effect = RuntimeError("fake shutdown error")
        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
            receipt = gateway.place_demo_buy(
                self.pair, self.analysis, risk_percent=0.25, reward_risk=2
            )
        self.assertEqual(receipt.state, "filled")
        self.assertEqual(receipt.deal_tickets, (8004,))

    def test_reject_without_zero_volume_and_without_ticket_evidence_stays_unknown(self):
        status = self._place_with(SimpleNamespace(
            retcode=10006, order=7002, deal=0, volume=None,
            request_id=93, comment="rejection with inconsistent ticket",
        ))
        self.assertEqual(status.state, "unknown")
        self.assertEqual(status.broker_ticket, 7002)
        self.assertNotIn("ORDER REJECTED", status)

    def test_no_result_remains_ambiguous_not_rejected(self):
        status = self._place_with(None)
        self.assertTrue(status.startswith("ORDER STATUS UNKNOWN:"))
        self.assertIn("requested volume=0.12", status)
        self.assertNotIn("rejected", status.lower())

    def test_precheck_failure_is_typed_not_sent_and_not_unresolved(self):
        mt5 = self._fake_mt5(SimpleNamespace(retcode=10009, order=0, deal=0, volume=0.12))
        mt5.order_check.return_value = SimpleNamespace(retcode=10016, comment="invalid stops")
        gateway = MT5DemoGateway()
        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
            receipt = gateway.place_demo_buy(
                self.pair, self.analysis, risk_percent=0.25, reward_risk=2
            )
        self.assertEqual(receipt.state, "not_sent")
        mt5.order_send.assert_not_called()

        with tempfile.TemporaryDirectory() as temporary:
            store = DemoOrderStateStore(Path(temporary) / "orders.sqlite3")
            reservation = store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=201,
                volume=0.12, stop_loss=99.9, take_profit=100.2,
            )
            result, _ = _persist_order_result(
                store, symbol="EURUSD", actual_symbol="EURUSD", side="BUY",
                closed_bar_timestamp=201, action=receipt, reservation_token=reservation.owner_token,
            )
            self.assertEqual(result, "not_sent")
            self.assertEqual(store.get_order_state("EURUSD", 201).state, "not_sent")
            self.assertEqual(store.unresolved_order_attempts(), ())
            store.close()

    def test_transport_unknown_stays_unresolved(self):
        receipt = self._place_with(None)
        self.assertEqual(receipt.state, "unknown")
        with tempfile.TemporaryDirectory() as temporary:
            store = DemoOrderStateStore(Path(temporary) / "orders.sqlite3")
            reservation = store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=202,
                volume=0.12, stop_loss=99.9, take_profit=100.2,
            )
            result, _ = _persist_order_result(
                store, symbol="EURUSD", actual_symbol="EURUSD", side="BUY",
                closed_bar_timestamp=202, action=receipt, reservation_token=reservation.owner_token,
            )
            self.assertEqual(result, "unknown")
            self.assertEqual(store.get_order_state("EURUSD", 202).state, "unknown")
            self.assertEqual(len(store.unresolved_order_attempts()), 1)
            store.close()

    def test_done_without_verified_volume_remains_unknown(self):
        receipt = self._place_with(SimpleNamespace(retcode=10009, order=7003, deal=8003, volume=None))
        self.assertEqual(receipt.state, "unknown")
        self.assertIsNone(receipt.executed_volume)
        self.assertEqual(receipt.broker_ticket, 7003)
        self.assertEqual(receipt.deal_ticket, 8003)

    def test_partial_runtime_receipt_is_durable_and_unresolved(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = DemoOrderStateStore(Path(temporary) / "orders.sqlite3")
            reservation = store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=123,
                volume=0.12, stop_loss=99.9, take_profit=100.2,
            )
            status, ticket = _persist_order_result(
                store, symbol="EURUSD", actual_symbol="EURUSD", side="BUY",
                closed_bar_timestamp=123,
                reservation_token=reservation.owner_token,
                action=OrderReceipt(
                    "BUY EURUSD partial fill unresolved; order ticket 7001; "
                    "deal ticket 8001; requested volume 0.12; executed volume 0.05",
                    state="partial", broker_ticket=7001, deal_ticket=8001,
                    executed_volume=0.05, requested_volume=0.12,
                ),
            )
            record = store.get_order_state("EURUSD", 123)
            self.assertEqual(status, "partial")
            self.assertEqual(ticket, 7001)
            self.assertEqual(record.state, "partial")
            self.assertEqual(record.broker_ticket, 7001)
            self.assertEqual(record.deal_ticket, 8001)
            self.assertEqual(record.deal_tickets, (8001,))
            self.assertAlmostEqual(record.executed_volume, 0.05)
            self.assertEqual(len(store.unresolved_order_attempts()), 1)
            store.close()
            restarted = DemoOrderStateStore(Path(temporary) / "orders.sqlite3")
            restored = restarted.get_order_state("EURUSD", 123)
            self.assertEqual(restored.deal_ticket, 8001)
            self.assertEqual(restored.deal_tickets, (8001,))
            self.assertAlmostEqual(restored.executed_volume, 0.05)
            self.assertEqual(restored.state, "partial")
            self.assertEqual(len(restarted.unresolved_order_attempts()), 1)
            restarted.close()
            store.close()

    def test_only_explicit_zero_fill_rejection_is_persisted_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = DemoOrderStateStore(Path(temporary) / "orders.sqlite3")
            reservation = store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=124,
                volume=0.12, stop_loss=99.9, take_profit=100.2,
            )
            status, _ = _persist_order_result(
                store, symbol="EURUSD", actual_symbol="EURUSD", side="BUY",
                closed_bar_timestamp=124,
                reservation_token=reservation.owner_token,
                action=OrderReceipt(
                    "ORDER REJECTED (zero fill confirmed): broker rejected order",
                    state="rejected",
                ),
            )
            self.assertEqual(status, "rejected")
            self.assertEqual(store.get_order_state("EURUSD", 124).state, "rejected")
            store.close()

    def test_restart_reconciles_multiple_deals_and_keeps_remainder_pending(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            journal = DemoTradeJournal(root / "journal.sqlite3")
            store = DemoOrderStateStore(journal.path)
            reservation = store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=456,
                volume=0.12, stop_loss=99.9, take_profit=100.2,
                account_login=77, account_server="Practice-A", account_trade_mode=0,
            )
            _persist_order_result(
                store, symbol="EURUSD", actual_symbol="EURUSD", side="BUY",
                closed_bar_timestamp=456,
                reservation_token=reservation.owner_token,
                action=OrderReceipt(
                    "partial", state="partial", broker_ticket=7001, deal_ticket=8001,
                    executed_volume=0.05, requested_volume=0.12,
                ),
            )
            store.close()

            coordinator = DeskAgentCoordinator(
                gateway=object(), journal=journal, state_path=root / "daily.json",
                kill_switch_path=root / "kill.json",
            )
            account = AccountSnapshot(5000, 5000, 0, "USD", login=77, server="Practice-A", free_margin=5000)
            broker = BrokerSnapshot(account, ())
            now_msc = int(time.time() * 1000)

            def deal(ticket, volume, *, symbol="EURUSDm", login=77, magic=DESK_MAGIC):
                return DemoDeal(
                    ticket=ticket, timestamp=now_msc, symbol=symbol, side="BUY",
                    entry="IN", volume=volume, price=1.0, profit=0.0,
                    commission=0.0, swap=0.0, fee=0.0, reason="client",
                    position_id=9001, order_ticket=7001, account_login=login,
                    account_server="Practice-A", magic_number=magic,
                )

            pending = PendingOrder(
                ticket=7001, symbol="EURUSDm", side="BUY", volume_initial=0.12,
                volume_current=0.07, magic_number=DESK_MAGIC,
                timestamp=int(time.time()), account_login=77,
            )
            status = coordinator._reconcile_unresolved_order_attempts(
                broker, [deal(8001, 0.05), deal(8100, 0.07, login=99)], [pending]
            )
            state = coordinator.order_state.get_order_state("EURUSD", 456)
            self.assertEqual(state.state, "partial")
            self.assertEqual(state.deal_tickets, (8001,))
            self.assertAlmostEqual(state.executed_volume, 0.05)
            self.assertEqual(len(coordinator.order_state.unresolved_order_attempts()), 1)
            self.assertIn("remain unresolved", status)

            status = coordinator._reconcile_unresolved_order_attempts(
                broker, [deal(8001, 0.05), deal(8002, 0.07)], []
            )
            state = coordinator.order_state.get_order_state("EURUSD", 456)
            self.assertEqual(state.state, "filled")
            self.assertEqual(state.deal_tickets, (8001, 8002))
            self.assertAlmostEqual(state.executed_volume, 0.12)
            self.assertEqual(coordinator.order_state.unresolved_order_attempts(), ())
            self.assertIn("1 durable order attempt(s) reconciled", status)

    def test_full_deal_volume_without_verified_pending_state_stays_unresolved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            journal = DemoTradeJournal(root / "journal.sqlite3")
            store = DemoOrderStateStore(journal.path)
            store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=457,
                volume=0.12, stop_loss=99.9, take_profit=100.2,
            )
            coordinator = DeskAgentCoordinator(
                gateway=object(), journal=journal, state_path=root / "daily.json",
                kill_switch_path=root / "kill.json",
            )
            broker = BrokerSnapshot(
                AccountSnapshot(5000, 5000, 0, "USD", login=77), ()
            )
            deal = DemoDeal(
                ticket=8201, timestamp=int(time.time() * 1000), symbol="EURUSD",
                side="BUY", entry="IN", volume=0.12, price=1.0, profit=0.0,
                commission=0.0, swap=0.0, fee=0.0, reason="client",
                position_id=9002, order_ticket=7201, account_login=77,
                magic_number=DESK_MAGIC,
            )
            coordinator._reconcile_unresolved_order_attempts(broker, [deal], None)
            state = coordinator.order_state.get_order_state("EURUSD", 457)
            self.assertEqual(state.state, "unknown")
            self.assertIsNone(state.broker_ticket)
            self.assertEqual(len(coordinator.order_state.unresolved_order_attempts()), 1)
            store.close()

    def test_read_open_orders_returns_account_bound_pending_volume(self):
        mt5 = self._fake_mt5(None)
        mt5.ORDER_TYPE_BUY_LIMIT = 2
        mt5.ORDER_TYPE_SELL_LIMIT = 3
        mt5.ORDER_TYPE_BUY_STOP = 4
        mt5.ORDER_TYPE_SELL_STOP = 5
        mt5.ORDER_TYPE_BUY_STOP_LIMIT = 6
        mt5.ORDER_TYPE_SELL_STOP_LIMIT = 7
        mt5.orders_get = mock.Mock(return_value=(SimpleNamespace(
            ticket=7001, symbol="EURUSDm", type=2, volume_initial=0.12,
            volume_current=0.07, magic=DESK_MAGIC, time_setup=int(time.time()),
        ),))
        gateway = MT5DemoGateway()
        with (
            mock.patch("mt5_demo.automatic_submission_stop", return_value=None),
            mock.patch.object(gateway, "_module", return_value=mt5),
        ):
            orders, status = gateway.read_open_orders(
                expected_account_login=77,
                expected_server="Broker-Demo",
                expected_trade_mode=mt5.ACCOUNT_TRADE_MODE_DEMO,
            )
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].ticket, 7001)
        self.assertEqual(orders[0].symbol, "EURUSDm")
        self.assertAlmostEqual(orders[0].volume_current, 0.07)
        self.assertEqual(orders[0].account_login, 77)
        self.assertIn("Verified 1 active", status)

    def test_unknown_partial_receipt_survives_restart_and_blocks_new_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            journal = DemoTradeJournal(root / "journal.sqlite3")
            store = DemoOrderStateStore(journal.path)
            reservation = store.reserve_order_attempt(
                symbol="EURUSD", side="BUY", closed_bar_timestamp=123456,
                volume=0.12, stop_loss=99.9, take_profit=100.2,
            )
            store.mark_order_unknown(
                symbol="EURUSD", closed_bar_timestamp=123456,
                reason="BUY EURUSD partial fill unresolved; order ticket 7001; deal ticket 8001; requested volume 0.12; executed volume 0.05; retcode 10010",
                broker_ticket=7001, reservation_token=reservation.owner_token,
            )
            store.close()

            # Reopen the durable state and verify the unresolved ticket and receipt survived.
            restarted = DemoOrderStateStore(journal.path)
            unresolved = restarted.unresolved_order_attempts()
            self.assertEqual(len(unresolved), 1)
            self.assertEqual(unresolved[0].state, "unknown")
            self.assertEqual(unresolved[0].broker_ticket, 7001)
            self.assertIn("executed volume 0.05", unresolved[0].comment)

            class OfflineNews:
                def fetch(self):
                    return (), "offline fake"

            class OfflineCalendar:
                def fetch(self):
                    return (), "offline fake"

            class FakeGateway:
                place_calls = 0

                def read_snapshot(self, symbols):
                    account = AccountSnapshot(5000, 5000, 0, "USD", login=77, free_margin=5000)
                    pairs = tuple(
                        PairSnapshot(
                            symbol, symbol, (), 1.0, 1.0001, 0.0001,
                            0.0001, 1.0, 0.01, 10.0, 0.01, 5, 0.0, (),
                        )
                        for symbol in symbols
                    )
                    return BrokerSnapshot(account, pairs)

            coordinator = DeskAgentCoordinator(
                gateway=FakeGateway(), news_agent=OfflineNews(),
                calendar_agent=OfflineCalendar(), journal=journal,
                state_path=root / "daily.json", kill_switch_path=root / "kill.json",
            )
            # Use the state loaded after restart, not a fresh empty store.
            coordinator.order_state.close()
            coordinator.order_state = restarted
            cycle = coordinator.run_cycle(
                auto_demo_enabled=True, expected_account_login=77,
                expected_trade_mode=0, risk_percent=0.25, reward_risk=2,
                max_daily_loss_percent=5, max_overall_loss_percent=10,
            )
            self.assertIn("source-code safety stop", cycle.bot_status.lower())
            self.assertEqual(coordinator.order_state.get_order_state("EURUSD", 123456).state, "unknown")
            self.assertEqual(coordinator.order_state.get_order_state("EURUSD", 123456).broker_ticket, 7001)
            self.assertEqual(len(coordinator.order_state.unresolved_order_attempts()), 1)


if __name__ == "__main__":
    unittest.main()
