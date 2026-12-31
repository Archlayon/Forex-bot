import unittest
from types import SimpleNamespace

from desk_runtime import _history_deals_match_account, _read_identity_bound_history
from mt5_demo import AccountSnapshot
from native_desk import _fresh_demo_snapshot_matches


class RuntimeIdentityHardeningTests(unittest.TestCase):
    def test_history_requires_strict_integer_mode_and_login(self):
        class Gateway:
            def read_deals(self, *, expected_account_login, expected_server, expected_trade_mode):
                return (), "Synced"

        gateway = Gateway()
        for login, mode in ((True, 0), (77.0, 0), (77, True), (77, 0.0)):
            with self.subTest(login=login, mode=mode):
                with self.assertRaises(RuntimeError):
                    _read_identity_bound_history(
                        gateway,
                        "read_deals",
                        expected_account_login=login,
                        expected_server="Practice-A",
                        expected_trade_mode=mode,
                    )

    def test_deal_login_must_be_positive_exact_int(self):
        account = AccountSnapshot(1000, 1000, 0, "USD", 77, server="Practice-A")
        for login in (77,):
            self.assertTrue(_history_deals_match_account(account, (SimpleNamespace(account_login=login, account_server="Practice-A"),)))
        for login in (True, 77.0, 0, -1, 78):
            with self.subTest(login=login):
                self.assertFalse(_history_deals_match_account(account, (SimpleNamespace(account_login=login, account_server="Practice-A"),)))

    def test_account_trade_mode_must_be_exact_int(self):
        for mode in (True, 0.0):
            account = AccountSnapshot(1000, 1000, mode, "USD", 77, server="Practice-A")
            self.assertFalse(_history_deals_match_account(account, ()))

    def test_demo_snapshot_requires_exact_fresh_identity_and_demo_mode(self):
        expected = AccountSnapshot(1000, 1000, 0, "USD", 77, server="Practice-A")

        def snapshot(login=77, server="Practice-A", mode=0):
            account = SimpleNamespace(
                login=login,
                server=server,
                trade_mode=mode,
                is_demo=(mode == 0),
            )
            return SimpleNamespace(account=account)

        self.assertTrue(_fresh_demo_snapshot_matches(snapshot(), expected))
        for current in (
            snapshot(login=78),
            snapshot(server="Practice-B"),
            snapshot(mode=2),
            snapshot(login=True),
            snapshot(mode=False),
        ):
            self.assertFalse(_fresh_demo_snapshot_matches(current, expected))
        self.assertFalse(_fresh_demo_snapshot_matches(None, expected))


if __name__ == "__main__":
    unittest.main()
