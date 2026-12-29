"""Subprocess crash/restart tests for account-scoped order reconciliation.

These tests never connect to MT5. The broker is represented by deterministic
identity-bound deal and pending-order values supplied to the reconciler.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from desk_order_state import DemoOrderStateStore
from desk_runtime import DeskAgentCoordinator
from mt5_demo import DESK_MAGIC, DemoDeal


REPO_ROOT = Path(__file__).resolve().parents[1]
ACCOUNT_LOGIN = 771234
ACCOUNT_SERVER = "Offline-Demo-A"
TRADE_MODE_DEMO = 0
SYMBOL = "EURUSD"
BAR = 1_900_000_000
VOLUME = 0.12


# Each child commits a real reservation, optionally persists a receipt ticket,
# optionally writes fake broker-side acceptance evidence, then exits without
# Python cleanup. The sidecar is our offline fake broker's durable state.
_CHILD = r'''
import json, os, sys, time
from pathlib import Path
from desk_order_state import DemoOrderStateStore

journal = Path(sys.argv[1])
mode = sys.argv[2]
sidecar = Path(sys.argv[3])
store = DemoOrderStateStore(journal)
kw = dict(symbol="EURUSD", side="BUY", closed_bar_timestamp=1900000000,
          volume=0.12, stop_loss=1.09, take_profit=1.12)
if mode != "legacy":
    kw.update(account_login=771234, account_server="Offline-Demo-A",
              account_trade_mode=0)
reservation = store.reserve_order_attempt(**kw)
if not reservation.acquired:
    os._exit(92)
if mode == "receipt":
    store.mark_order_unknown(symbol="EURUSD", closed_bar_timestamp=1900000000,
        reservation_token=reservation.owner_token, broker_ticket=7001,
        reason="Receipt durably recorded before simulated crash.")
elif mode == "accepted_ticketless":
    # Fake broker acceptance is durable outside the order-state DB, while the
    # process dies before persisting any acknowledgement/receipt to that DB.
    sidecar.write_text(json.dumps({"accepted": True, "ticket": 7001,
                                   "volume": 0.12}), encoding="utf-8")
    with sidecar.open("rb") as f:
        os.fsync(f.fileno())
os._exit(91)
'''


class RestartAccountCrashTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.journal = self.root / "journal.sqlite3"
        self.sidecar = self.root / "fake-broker.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _crash_child(self, mode: str) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        completed = subprocess.run(
            [sys.executable, "-c", _CHILD, str(self.journal), mode, str(self.sidecar)],
            cwd=REPO_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(
            completed.returncode, 91,
            f"crash child exit={completed.returncode}; stderr={completed.stderr}",
        )

    def _reopened_store(self) -> DemoOrderStateStore:
        return DemoOrderStateStore(self.journal)

    def _coordinator(self, store: DemoOrderStateStore) -> DeskAgentCoordinator:
        # Bypass construction of unrelated services; invoke only the real
        # reconciliation method against the real reopened SQLite store.
        coordinator = DeskAgentCoordinator.__new__(DeskAgentCoordinator)
        coordinator.order_state = store
        return coordinator

    def _broker(self, server: str = ACCOUNT_SERVER):
        return SimpleNamespace(account=SimpleNamespace(
            login=ACCOUNT_LOGIN, server=server, trade_mode=TRADE_MODE_DEMO,
        ))

    def _deal(self, *, order_ticket: int = 7001, volume: float = VOLUME,
              server: str = ACCOUNT_SERVER) -> DemoDeal:
        # DemoDeal carries account login but not server. Runtime reconciliation
        # is passed only deals already returned by an identity-bound history
        # read; broker snapshot server is checked against the persisted scope.
        del server
        return DemoDeal(
            ticket=8001, timestamp=int(time.time() * 1000), symbol=SYMBOL,
            side="BUY", entry="IN", volume=volume, price=1.1, profit=0.0,
            commission=0.0, swap=0.0, fee=0.0, reason="offline fake",
            position_id=9001, order_ticket=order_ticket,
            account_login=ACCOUNT_LOGIN, account_server=ACCOUNT_SERVER,
            magic_number=DESK_MAGIC,
        )

    def _reconcile(self, store: DemoOrderStateStore, *, server: str,
                   deals: tuple[DemoDeal, ...], pending=()) -> str:
        return self._coordinator(store)._reconcile_unresolved_order_attempts(
            self._broker(server), deals, pending,
        )

    def _state(self, store: DemoOrderStateStore):
        return store.get_order_state(SYMBOL, BAR)

    def test_crash_after_durable_reservation_reopens_and_cannot_reserve_again(self):
        self._crash_child("reservation")
        store = self._reopened_store()
        try:
            state = self._state(store)
            self.assertEqual(state.state, "submitted")
            self.assertEqual(state.account_login, ACCOUNT_LOGIN)
            self.assertEqual(state.account_server, ACCOUNT_SERVER)
            self.assertEqual(state.account_trade_mode, TRADE_MODE_DEMO)
            duplicate = store.reserve_order_attempt(
                symbol=SYMBOL, side="BUY", closed_bar_timestamp=BAR,
                volume=VOLUME, stop_loss=1.09, take_profit=1.12,
                account_login=ACCOUNT_LOGIN, account_server=ACCOUNT_SERVER,
                account_trade_mode=TRADE_MODE_DEMO,
            )
            self.assertFalse(duplicate.acquired)
            self.assertIsNone(duplicate.owner_token)
            self._reconcile(store, server=ACCOUNT_SERVER, deals=(), pending=())
            self.assertEqual(self._state(store).state, "unknown")
            self.assertEqual(len(store.unresolved_order_attempts()), 1)
        finally:
            store.close()

    def test_crash_after_fake_acceptance_before_receipt_stays_ticketless_and_blocked(self):
        self._crash_child("accepted_ticketless")
        accepted = json.loads(self.sidecar.read_text(encoding="utf-8"))
        self.assertEqual(accepted, {"accepted": True, "ticket": 7001, "volume": VOLUME})
        store = self._reopened_store()
        try:
            self.assertIsNone(self._state(store).broker_ticket)
            # Same account, symbol, side, time window, magic and exact economics
            # are deliberately insufficient without a persisted correlation ID.
            self._reconcile(store, server=ACCOUNT_SERVER,
                            deals=(self._deal(order_ticket=accepted["ticket"]),), pending=())
            self.assertEqual(self._state(store).state, "unknown")
            self.assertIsNone(self._state(store).broker_ticket)
            self.assertEqual(len(store.unresolved_order_attempts()), 1)
            duplicate = store.reserve_order_attempt(
                symbol=SYMBOL, side="BUY", closed_bar_timestamp=BAR,
                volume=VOLUME, stop_loss=1.09, take_profit=1.12,
                account_login=ACCOUNT_LOGIN, account_server=ACCOUNT_SERVER,
                account_trade_mode=TRADE_MODE_DEMO,
            )
            self.assertFalse(duplicate.acquired)
        finally:
            store.close()

    def test_exact_ticket_deal_reconciles_only_after_all_scope_survives_restart(self):
        self._crash_child("receipt")
        store = self._reopened_store()
        try:
            state = self._state(store)
            self.assertEqual(state.broker_ticket, 7001)
            self.assertEqual((state.account_login, state.account_server,
                              state.account_trade_mode),
                             (ACCOUNT_LOGIN, ACCOUNT_SERVER, TRADE_MODE_DEMO))
            self._reconcile(store, server=ACCOUNT_SERVER,
                            deals=(self._deal(order_ticket=7001),), pending=())
            self.assertEqual(self._state(store).state, "filled")
            self.assertFalse(store.unresolved_order_attempts())
            duplicate = store.reserve_order_attempt(
                symbol=SYMBOL, side="BUY", closed_bar_timestamp=BAR,
                volume=VOLUME, stop_loss=1.09, take_profit=1.12,
                account_login=ACCOUNT_LOGIN, account_server=ACCOUNT_SERVER,
                account_trade_mode=TRADE_MODE_DEMO,
            )
            self.assertFalse(duplicate.acquired)
        finally:
            store.close()

    def test_matching_ticket_and_deal_from_another_server_cannot_clear_attempt(self):
        self._crash_child("receipt")
        store = self._reopened_store()
        try:
            self._reconcile(store, server="Offline-Demo-B",
                            deals=(self._deal(order_ticket=7001),), pending=())
            self.assertNotEqual(self._state(store).state, "filled")
            self.assertEqual(len(store.unresolved_order_attempts()), 1)
        finally:
            store.close()

    def test_legacy_unscoped_record_remains_unresolved_after_restart(self):
        self._crash_child("legacy")
        store = self._reopened_store()
        try:
            # Even a persisted ticket and otherwise exact deal cannot upgrade a
            # legacy row whose account identity was never durably recorded.
            store.mark_order_unknown(
                symbol=SYMBOL, closed_bar_timestamp=BAR, broker_ticket=7001,
                reason="Legacy persisted receipt.",
            )
            store.close()
            store = self._reopened_store()
            self._reconcile(store, server=ACCOUNT_SERVER,
                            deals=(self._deal(order_ticket=7001),), pending=())
            self.assertNotEqual(self._state(store).state, "filled")
            self.assertEqual(len(store.unresolved_order_attempts()), 1)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
