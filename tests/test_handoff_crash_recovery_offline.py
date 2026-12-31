"""Offline process-crash diagnostics for durable order handoff.

This module is intentionally test-only: it composes the production SQLite
state store and production reconciliation method with a durable fake broker.
There is no production crash-injection seam or proven runtime coordinator
around the cross-process handoff. Passing here is not runtime end-to-end proof,
not broker/MT5 evidence, and not a reason to weaken any execution stop.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from desk_order_state import DemoOrderStateStore
from desk_runtime import DESK_MAGIC, DeskAgentCoordinator
from mt5_demo import AccountSnapshot, BrokerSnapshot, DemoDeal


SYMBOL = "EURUSD"
BAR = 1_900_000_000
VOLUME = 0.01
ACCOUNT = {
    "account_login": 77123,
    "account_server": "Offline-Practice-A",
    "account_trade_mode": 0,
}
TICKET = 42424
EXIT_CRASH = 86


def _block_network(*_args, **_kwargs):
    raise AssertionError("offline crash test attempted network access")


def _write_fake_broker_acceptance(path: Path) -> int:
    """Persist one fake acceptance atomically, independently of the order DB."""
    accepted = []
    if path.exists():
        accepted = json.loads(path.read_text(encoding="utf-8"))
    ticket = TICKET + len(accepted)
    accepted.append({
        "ticket": ticket,
        "symbol": SYMBOL,
        "side": "BUY",
        "volume": VOLUME,
        "account_login": ACCOUNT["account_login"],
        "account_server": ACCOUNT["account_server"],
        "magic_number": DESK_MAGIC,
    })
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8") as stream:
        json.dump(accepted, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp_path, path)
    return ticket


def _worker(stage: str, state_dir: Path, broker_path: Path) -> None:
    """Child process that exits abruptly at the named handoff boundary."""
    with mock.patch.object(socket.socket, "connect", side_effect=_block_network), \
         mock.patch.object(socket, "create_connection", side_effect=_block_network):
        store = DemoOrderStateStore(state_dir / "journal.json")
        with store.reservation_lock(SYMBOL, BAR):
            reservation = store.reserve_order_attempt(
                symbol=SYMBOL,
                side="BUY",
                closed_bar_timestamp=BAR,
                volume=VOLUME,
                stop_loss=1.09,
                take_profit=1.12,
                order_type="BUY",
                **ACCOUNT,
            )
        if not reservation.acquired or reservation.owner_token is None:
            raise AssertionError("fresh child did not acquire its durable reservation")
        store.verify_live_identity()

        if stage == "after_reservation":
            os._exit(EXIT_CRASH)
        if stage == "before_fake_acceptance":
            # This is immediately before the fake callback would accept.
            os._exit(EXIT_CRASH)

        ticket = _write_fake_broker_acceptance(broker_path)
        if stage == "after_fake_acceptance_before_receipt":
            # Fake broker acceptance is durable; journal still has no ticket.
            os._exit(EXIT_CRASH)
        if stage == "after_persisted_receipt":
            # Persist the returned ticket but leave the result unresolved. This
            # isolates restart reconciliation from the receipt write boundary.
            if not store.mark_order_unknown(
                symbol=SYMBOL,
                closed_bar_timestamp=BAR,
                reason="Diagnostic fake receipt persisted; reconcile after restart.",
                reservation_token=reservation.owner_token,
                broker_ticket=ticket,
            ):
                raise AssertionError("real store rejected fake receipt ticket write")
            os._exit(EXIT_CRASH)
        raise AssertionError(f"unknown worker stage: {stage}")


def _deal_from_fake_acceptance(item: dict) -> DemoDeal:
    return DemoDeal(
        ticket=int(item["ticket"]) + 1000,
        timestamp=BAR,
        symbol=item["symbol"],
        side=item["side"],
        entry="IN",
        volume=float(item["volume"]),
        price=1.1,
        profit=0.0,
        commission=0.0,
        swap=0.0,
        fee=0.0,
        reason="expert",
        position_id=int(item["ticket"]),
        order_ticket=int(item["ticket"]),
        account_login=int(item["account_login"]),
        account_server=item["account_server"],
        magic_number=int(item["magic_number"]),
    )


class HandoffCrashRecoveryOfflineTests(unittest.TestCase):
    def _run_crashed_child(self, stage: str, root: Path) -> Path:
        state_dir = root / "state"
        state_dir.mkdir()
        broker_path = root / "fake_broker.json"
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "PYTHONIOENCODING": "utf-8",
        }
        for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"):
            if key in os.environ:
                env[key] = os.environ[key]
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker", stage,
             str(state_dir), str(broker_path)],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            EXIT_CRASH,
            f"worker did not reach requested crash boundary: "
            f"stdout={completed.stdout!r} stderr={completed.stderr!r}",
        )
        return broker_path

    @staticmethod
    def _reconcile_after_restart(store: DemoOrderStateStore, broker_items: list[dict]):
        coordinator = object.__new__(DeskAgentCoordinator)
        coordinator.order_state = store
        account = AccountSnapshot(
            balance=1000.0,
            equity=1000.0,
            trade_mode=ACCOUNT["account_trade_mode"],
            currency="USD",
            login=ACCOUNT["account_login"],
            server=ACCOUNT["account_server"],
        )
        deals = tuple(_deal_from_fake_acceptance(item) for item in broker_items)
        return coordinator._reconcile_unresolved_order_attempts(
            BrokerSnapshot(account, ()), deals, pending_orders=()
        )

    @staticmethod
    def _load_acceptances(path: Path) -> list[dict]:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def test_crash_boundaries_reopen_reconcile_and_never_resubmit(self) -> None:
        """Real store survives four boundaries; retry is barred by same-bar row."""
        stages = (
            "after_reservation",
            "before_fake_acceptance",
            "after_fake_acceptance_before_receipt",
            "after_persisted_receipt",
        )
        for stage in stages:
            with self.subTest(stage=stage), tempfile.TemporaryDirectory(
                prefix="handoff-crash-recovery-"
            ) as temporary:
                root = Path(temporary)
                broker_path = self._run_crashed_child(stage, root)
                accepted_before_restart = self._load_acceptances(broker_path)

                # Fresh object/process boundary: reload persisted SQLite state and
                # call the production reconciliation method directly.
                store = DemoOrderStateStore(root / "state" / "journal.json")
                try:
                    before = store.get_order_state(SYMBOL, BAR)
                    self.assertIsNotNone(before, "durable reservation disappeared on restart")
                    self.assertEqual(
                        (before.account_login, before.account_server, before.account_trade_mode),
                        (ACCOUNT["account_login"], ACCOUNT["account_server"], ACCOUNT["account_trade_mode"]),
                    )

                    status = self._reconcile_after_restart(store, accepted_before_restart)
                    after = store.get_order_state(SYMBOL, BAR)
                    self.assertIsNotNone(after)
                    if stage == "after_persisted_receipt":
                        self.assertEqual(len(accepted_before_restart), 1)
                        self.assertEqual(after.state, "filled")
                        self.assertEqual(after.broker_ticket, accepted_before_restart[0]["ticket"])
                        self.assertIn("1 durable order attempt(s) reconciled", status)
                    else:
                        self.assertEqual(after.state, "unknown")
                        self.assertIn("remain unresolved", status)
                        if stage == "after_fake_acceptance_before_receipt":
                            # Broker evidence exists, but no persisted ticket binds
                            # it; matching symbol/time/volume is not authority.
                            self.assertEqual(len(accepted_before_restart), 1)
                            self.assertIsNone(after.broker_ticket)
                        else:
                            self.assertEqual(accepted_before_restart, [])

                    # A restarted process cannot acquire the same durable bar;
                    # therefore it has no submission capability and does not
                    # invoke any fake callback or mutate the fake broker ledger.
                    with store.reservation_lock(SYMBOL, BAR):
                        retry = store.reserve_order_attempt(
                            symbol=SYMBOL,
                            side="BUY",
                            closed_bar_timestamp=BAR,
                            volume=VOLUME,
                            stop_loss=1.09,
                            take_profit=1.12,
                            order_type="BUY",
                            **ACCOUNT,
                        )
                    self.assertFalse(retry.acquired)
                    self.assertIsNone(retry.owner_token)
                    self.assertEqual(self._load_acceptances(broker_path), accepted_before_restart)
                finally:
                    store.close()

    def test_wrong_identity_evidence_cannot_reconcile_persisted_ticket(self) -> None:
        """A ticket alone is insufficient when broker/account identity differs."""
        with tempfile.TemporaryDirectory(prefix="handoff-identity-binding-") as temporary:
            root = Path(temporary)
            broker_path = self._run_crashed_child("after_persisted_receipt", root)
            store = DemoOrderStateStore(root / "state" / "journal.json")
            try:
                record = store.get_order_state(SYMBOL, BAR)
                self.assertEqual(record.state, "unknown")
                self.assertEqual(record.broker_ticket, TICKET)
                coordinator = object.__new__(DeskAgentCoordinator)
                coordinator.order_state = store
                wrong_account = AccountSnapshot(
                    1000.0, 1000.0, 0, "USD", login=ACCOUNT["account_login"] + 1,
                    server=ACCOUNT["account_server"],
                )
                result = coordinator._reconcile_unresolved_order_attempts(
                    BrokerSnapshot(wrong_account, ()),
                    tuple(_deal_from_fake_acceptance(item) for item in self._load_acceptances(broker_path)),
                    pending_orders=None,
                )
                after = store.get_order_state(SYMBOL, BAR)
                self.assertNotEqual(after.state, "filled")
                self.assertEqual(after.account_login, ACCOUNT["account_login"])
                self.assertIn("remain unresolved", result)
            finally:
                store.close()


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--worker":
    _worker(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
