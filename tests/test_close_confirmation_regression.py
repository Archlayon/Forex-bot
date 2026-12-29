"""Offline-only regression tests for verified MT5 position closes."""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from mt5_demo import DESK_MAGIC, MT5DemoGateway


ACCOUNT = dict(trade_mode=0, login=123, server="Broker-Demo")
POSITION = SimpleNamespace(
    ticket=42, symbol="EURUSD", magic=DESK_MAGIC, type=0, volume=0.10,
)


def _fake_gateway(*, result=None, post_positions=(), account_sequence=None):
    """Fake only: first two ticket reads are pre-submit; third is post-submit."""
    position_reads = []

    def positions_get(*, ticket=None):
        position_reads.append(ticket)
        if len(position_reads) <= 2:
            return (POSITION,)
        if isinstance(post_positions, BaseException):
            raise post_positions
        return post_positions

    accounts = list(account_sequence or [dict(ACCOUNT) for _ in range(4)])

    def account_info():
        if accounts:
            details = accounts.pop(0)
        else:
            details = dict(ACCOUNT)
        return SimpleNamespace(**details)

    mt5 = SimpleNamespace(
        initialize=mock.Mock(return_value=True),
        shutdown=mock.Mock(),
        account_info=mock.Mock(side_effect=account_info),
        positions_get=mock.Mock(side_effect=positions_get),
        symbol_info=mock.Mock(return_value=SimpleNamespace(
            trade_exemode=2, filling_mode=2,
        )),
        symbol_info_tick=mock.Mock(return_value=SimpleNamespace(
            bid=1.1000, ask=1.1001, time=int(time.time()),
        )),
        POSITION_TYPE_BUY=0,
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
        order_check=mock.Mock(return_value=SimpleNamespace(retcode=0, comment="ok")),
        order_send=mock.Mock(return_value=result or SimpleNamespace(
            retcode=10009, order=51, volume=0.10, comment="Done",
        )),
        last_error=mock.Mock(return_value=(0, "ok")),
    )
    gateway = MT5DemoGateway()
    return gateway, mt5


def _close(gateway):
    return gateway.close_demo_position(
        42, "EURUSD", expected_account_login=123,
        expected_server="Broker-Demo", required_trade_mode=0,
    )


class CloseConfirmationRegressionTests(unittest.TestCase):
    def _run(self, *, result=None, post_positions=(), account_sequence=None):
        gateway, mt5 = _fake_gateway(
            result=result, post_positions=post_positions,
            account_sequence=account_sequence,
        )
        with mock.patch.object(gateway, "_module", return_value=mt5):
            status = _close(gateway)
        return status, mt5

    def test_done_full_volume_and_post_query_absence_confirms_close(self):
        status, mt5 = self._run(post_positions=())
        self.assertEqual(status, "Position 42 closed.")
        self.assertEqual(mt5.positions_get.call_count, 3)
        self.assertEqual(mt5.positions_get.call_args.kwargs, {"ticket": 42})
        self.assertEqual(mt5.account_info.call_count, 4)

    def test_done_underfill_with_remaining_position_is_not_reported_closed(self):
        result = SimpleNamespace(retcode=10009, order=51, volume=0.01, comment="Done")
        status, mt5 = self._run(result=result, post_positions=(POSITION,))
        self.assertIn("Close status unknown", status)
        self.assertIn("0.01", status)
        self.assertIn("0.1", status)
        self.assertNotEqual(status, "Position 42 closed.")
        mt5.order_send.assert_called_once()

    def test_done_full_receipt_but_position_remains_reports_exposure(self):
        status, _ = self._run(post_positions=(POSITION,))
        self.assertIn("was not confirmed", status)
        self.assertIn("0.1 volume remains open", status)
        self.assertNotEqual(status, "Position 42 closed.")

    def test_post_close_position_query_failure_preserves_ambiguity(self):
        status, mt5 = self._run(post_positions=None)
        self.assertIn("could not verify the position", status)
        self.assertNotEqual(status, "Position 42 closed.")
        mt5.order_send.assert_called_once()

    def test_post_close_position_query_exception_preserves_ambiguity(self):
        status, _ = self._run(post_positions=RuntimeError("fake read failed"))
        self.assertIn("post-close broker verification failed", status)
        self.assertNotEqual(status, "Position 42 closed.")

    def test_account_change_before_post_query_prevents_claim_and_query(self):
        changed = dict(ACCOUNT, login=999)
        accounts = [dict(ACCOUNT), dict(ACCOUNT), changed, dict(ACCOUNT)]
        status, mt5 = self._run(post_positions=(), account_sequence=accounts)
        self.assertIn("account identity changed after submission", status)
        self.assertNotEqual(status, "Position 42 closed.")
        self.assertEqual(mt5.positions_get.call_count, 2)

    def test_account_change_after_post_query_prevents_claim(self):
        changed = dict(ACCOUNT, server="Other-Demo")
        accounts = [dict(ACCOUNT), dict(ACCOUNT), dict(ACCOUNT), changed]
        status, mt5 = self._run(post_positions=(), account_sequence=accounts)
        self.assertIn("account identity changed during post-close verification", status)
        self.assertNotEqual(status, "Position 42 closed.")
        self.assertEqual(mt5.positions_get.call_count, 3)

    def test_each_account_identity_component_is_checked_before_and_after_query(self):
        for query_boundary in (2, 3):
            for field, wrong_value in (
                ("login", 999),
                ("server", "Other-Demo"),
                ("trade_mode", 2),
            ):
                with self.subTest(query_boundary=query_boundary, field=field):
                    accounts = [dict(ACCOUNT) for _ in range(4)]
                    accounts[query_boundary][field] = wrong_value
                    status, mt5 = self._run(
                        post_positions=(), account_sequence=accounts,
                    )
                    self.assertNotEqual(status, "Position 42 closed.")
                    self.assertIn("identity changed", status)
                    self.assertEqual(mt5.order_send.call_count, 1)

    def test_partial_close_retcode_never_claims_closed_or_retries(self):
        result = SimpleNamespace(retcode=10010, order=51, volume=0.04, comment="partial")
        status, mt5 = self._run(result=result, post_positions=(POSITION,))
        self.assertIn("was partial", status)
        self.assertIn("do not retry blindly", status)
        self.assertNotEqual(status, "Position 42 closed.")
        mt5.order_send.assert_called_once()
        self.assertEqual(mt5.positions_get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
