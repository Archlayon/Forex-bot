import unittest
from types import SimpleNamespace
from unittest import mock

from mt5_demo import DESK_MAGIC, MT5DemoGateway


class DemoHistoryIdentityRegressionTests(unittest.TestCase):
    def _fake_mt5(self, *, login=77, trade_mode=0, server="Practice-A", history=()):
        mt5 = mock.Mock()
        mt5.ACCOUNT_TRADE_MODE_DEMO = 0
        mt5.ACCOUNT_TRADE_MODE_REAL = 2
        mt5.DEAL_TYPE_BUY = 0
        mt5.DEAL_TYPE_SELL = 1
        mt5.DEAL_ENTRY_IN = 0
        mt5.DEAL_ENTRY_OUT = 1
        mt5.DEAL_ENTRY_INOUT = 2
        mt5.DEAL_ENTRY_OUT_BY = 3
        mt5.initialize.return_value = True
        mt5.account_info.return_value = SimpleNamespace(
            login=login,
            trade_mode=trade_mode,
            server=server,
        )
        mt5.history_deals_get.return_value = history
        return mt5

    @staticmethod
    def _deal(*, magic=DESK_MAGIC):
        return SimpleNamespace(
            ticket=101,
            time=1_735_000_000,
            time_msc=1_735_000_000_123,
            symbol="EURUSD",
            type=0,
            entry=1,
            volume=0.1,
            price=1.1,
            profit=-2.5,
            commission=0.0,
            swap=0.0,
            fee=0.0,
            reason="fixture",
            position_id=55,
            order=202,
            magic=magic,
        )

    def test_matching_expected_login_syncs_history_and_stamps_account(self):
        mt5 = self._fake_mt5(history=(self._deal(),))
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            deals, status = gateway.read_demo_deals(
                expected_account_login=77,
                expected_server="Practice-A",
                expected_trade_mode=0,
            )

        self.assertTrue(status.startswith("Synced 1"))
        self.assertEqual(len(deals), 1)
        self.assertEqual(deals[0].account_login, 77)
        mt5.history_deals_get.assert_called_once()
        mt5.shutdown.assert_called_once()

    def test_mismatched_expected_login_blocks_history_read(self):
        mt5 = self._fake_mt5(login=88, history=(self._deal(),))
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            deals, status = gateway.read_demo_deals(
                expected_account_login=77,
                expected_server="Practice-A",
                expected_trade_mode=0,
            )

        self.assertEqual(deals, ())
        self.assertIn("account identity changed", status)
        mt5.history_deals_get.assert_not_called()
        mt5.shutdown.assert_called_once()

    def test_missing_connected_login_fails_expected_login_check_closed(self):
        mt5 = self._fake_mt5(login=None, history=(self._deal(),))
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            deals, status = gateway.read_demo_deals(
                expected_account_login=77,
                expected_server="Practice-A",
                expected_trade_mode=0,
            )

        self.assertEqual(deals, ())
        self.assertIn("identity could not be verified", status)
        mt5.history_deals_get.assert_not_called()
        mt5.shutdown.assert_called_once()

    def test_missing_or_blank_server_blocks_history_before_query(self):
        for server in (None, "  "):
            with self.subTest(server=server):
                mt5 = self._fake_mt5(server=server, history=(self._deal(),))
                gateway = MT5DemoGateway()
                with mock.patch.object(gateway, "_module", return_value=mt5):
                    deals, status = gateway.read_demo_deals(
                expected_account_login=77,
                expected_server="Practice-A",
                expected_trade_mode=0,
            )

                self.assertEqual(deals, ())
                self.assertIn("identity could not be verified", status)
                mt5.history_deals_get.assert_not_called()
                mt5.shutdown.assert_called_once()

    def test_account_identity_change_during_history_discards_even_empty_history(self):
        changes = (
            (88, 0, "Practice-A"),
            (77, 2, "Practice-A"),
            (77, 0, "Practice-B"),
            (77, 0, "  "),
        )
        for login, trade_mode, server in changes:
            with self.subTest(login=login, trade_mode=trade_mode, server=server):
                mt5 = self._fake_mt5(history=())
                mt5.account_info.side_effect = [
                    SimpleNamespace(login=77, trade_mode=0, server="Practice-A"),
                    SimpleNamespace(login=login, trade_mode=trade_mode, server=server),
                ]
                gateway = MT5DemoGateway()
                with mock.patch.object(gateway, "_module", return_value=mt5):
                    deals, status = gateway.read_demo_deals(
                expected_account_login=77,
                expected_server="Practice-A",
                expected_trade_mode=0,
            )

                self.assertEqual(deals, ())
                self.assertIn("account changed during deal-history sync", status)
                mt5.history_deals_get.assert_called_once()
                self.assertEqual(mt5.account_info.call_count, 2)
                mt5.shutdown.assert_called_once()

    def test_account_identity_change_during_nonempty_history_discards_deals(self):
        mt5 = self._fake_mt5(history=(self._deal(),))
        mt5.account_info.side_effect = [
            SimpleNamespace(login=77, trade_mode=0, server="Practice-A"),
            SimpleNamespace(login=88, trade_mode=0, server="Practice-A"),
        ]
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            deals, status = gateway.read_demo_deals(
                expected_account_login=77,
                expected_server="Practice-A",
                expected_trade_mode=0,
            )

        self.assertEqual(deals, ())
        self.assertIn("account changed during deal-history sync", status)
        mt5.history_deals_get.assert_called_once()
        mt5.shutdown.assert_called_once()

    def test_post_query_identity_read_failure_discards_history(self):
        mt5 = self._fake_mt5(history=(self._deal(),))
        mt5.account_info.side_effect = [
            SimpleNamespace(login=77, trade_mode=0, server="Practice-A"),
            RuntimeError("offline fixture failure"),
        ]
        gateway = MT5DemoGateway()
        with mock.patch.object(gateway, "_module", return_value=mt5):
            deals, status = gateway.read_demo_deals(
                expected_account_login=77,
                expected_server="Practice-A",
                expected_trade_mode=0,
            )

        self.assertEqual(deals, ())
        self.assertIn("account changed during deal-history sync", status)
        mt5.history_deals_get.assert_called_once()
        mt5.shutdown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
