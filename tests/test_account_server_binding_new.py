from types import SimpleNamespace

import pytest

from mt5_demo import AccountSnapshot, BrokerSnapshot, MT5DemoGateway


LOGIN = 77123
SERVER = "Demo-Alpha"
MODE = 0


def account(server=SERVER, mode=MODE):
    return SimpleNamespace(login=LOGIN, server=server, trade_mode=mode)


class FakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_REAL = 2

    def __init__(self, initial, history_change=None):
        self.current = initial
        self.history_change = history_change
        self.history_calls = 0
        self.shutdown_calls = 0

    def initialize(self):
        return True

    def shutdown(self):
        self.shutdown_calls += 1

    def last_error(self):
        return "fake offline error"

    def account_info(self):
        return self.current

    def history_deals_get(self, *_args):
        self.history_calls += 1
        if self.history_change is not None:
            self.current = self.history_change
        return ()


def history(gateway, server=SERVER, mode=MODE):
    return gateway.read_demo_deals(
        7,
        expected_account_login=LOGIN,
        expected_server=server,
        expected_trade_mode=mode,
    )


def test_history_rejects_same_login_server_swap_before_query(monkeypatch):
    mt5 = FakeMT5(account(server="Demo-Beta"))
    gateway = MT5DemoGateway()
    monkeypatch.setattr(gateway, "_module", lambda: mt5)

    deals, status = history(gateway)

    assert deals == ()
    assert "identity changed" in status
    assert mt5.history_calls == 0
    assert mt5.shutdown_calls == 1


def test_history_discards_results_if_server_changes_during_query(monkeypatch):
    mt5 = FakeMT5(account(), history_change=account(server="Demo-Beta"))
    gateway = MT5DemoGateway()
    monkeypatch.setattr(gateway, "_module", lambda: mt5)

    deals, status = history(gateway)

    assert deals == ()
    assert "during deal-history sync" in status
    assert mt5.history_calls == 1


def test_history_rejects_trade_mode_mismatch_even_when_login_server_match(monkeypatch):
    mt5 = FakeMT5(account(mode=2))
    gateway = MT5DemoGateway()
    monkeypatch.setattr(gateway, "_module", lambda: mt5)

    deals, status = history(gateway)

    assert deals == ()
    assert "identity changed" in status
    assert mt5.history_calls == 0


def test_history_succeeds_with_stable_complete_identity(monkeypatch):
    mt5 = FakeMT5(account())
    gateway = MT5DemoGateway()
    monkeypatch.setattr(gateway, "_module", lambda: mt5)

    deals, status = history(gateway)

    assert deals == ()
    assert status == "Synced 0 recent MT5 trade(s)."
    assert mt5.history_calls == 1


def test_demo_test_order_worker_blocks_same_login_on_different_server(monkeypatch):
    gateway = MT5DemoGateway()
    # Isolate gateway identity validation from the global source stop.
    monkeypatch.setattr("mt5_demo.automatic_submission_stop", lambda *_a, **_k: None)
    switched_snapshot = BrokerSnapshot(
        AccountSnapshot(
            balance=1000,
            equity=1000,
            trade_mode=MODE,
            currency="USD",
            login=LOGIN,
            server="Demo-Beta",
        ),
        (),
    )
    monkeypatch.setattr(gateway, "read_snapshot", lambda _symbols: switched_snapshot)
    sent = []
    monkeypatch.setattr(gateway, "_place_demo_order", lambda *args, **kwargs: sent.append(kwargs))

    status = gateway.place_demo_test_order(
        "EURUSD",
        "BUY",
        expected_account_login=LOGIN,
        expected_server=SERVER,
        expected_trade_mode=MODE,
    )

    assert "identity changed" in status
    assert sent == []


def test_live_entry_requires_user_authorization_and_propagates_full_identity(monkeypatch):
    gateway = MT5DemoGateway()
    # Exercise this gateway authorization unit independently of the source stop.
    monkeypatch.setattr("mt5_demo.automatic_submission_stop", lambda *_a, **_k: None)
    sent = []
    monkeypatch.setattr(gateway, "_place_demo_order", lambda *args, **kwargs: sent.append(kwargs) or "sent")

    blocked = gateway.place_live_buy(
        None,
        None,
        risk_percent=0.1,
        reward_risk=1,
        live_authorized=False,
        expected_account_login=LOGIN,
        expected_server=SERVER,
        expected_trade_mode=2,
    )
    assert "not authorized" in blocked
    assert sent == []

    accepted = gateway.place_live_buy(
        None,
        None,
        risk_percent=0.1,
        reward_risk=1,
        live_authorized=True,
        expected_account_login=LOGIN,
        expected_server=SERVER,
        expected_trade_mode=2,
    )
    assert accepted == "sent"
    assert sent[0]["expected_account_login"] == LOGIN
    assert sent[0]["expected_server"] == SERVER
    assert sent[0]["expected_trade_mode"] == 2
    assert sent[0]["required_trade_mode"] == 2


def test_live_entry_fails_closed_when_identity_cannot_propagate():
    gateway = MT5DemoGateway()

    with pytest.raises(TypeError):
        gateway.place_live_buy(
            None,
            None,
            risk_percent=0.1,
            reward_risk=1,
            live_authorized=True,
            expected_account_login=LOGIN,
        )
