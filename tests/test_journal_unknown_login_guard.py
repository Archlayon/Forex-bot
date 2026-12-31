"""Loss-streak safety must block potentially relevant incomplete deal identities."""

from __future__ import annotations

import sqlite3

import pytest

from desk_journal import DemoTradeJournal
from mt5_demo import DemoDeal

LOGIN = 77
SERVER = "Practice-A"
OTHER_SERVER = "Practice-B"


def _deal(ticket: int, *, login: int | None, server: str | None) -> DemoDeal:
    return DemoDeal(
        ticket=ticket,
        timestamp=1_600_000_000_000 + ticket * 1_000,
        symbol="EURUSD",
        side="SELL",
        entry="OUT",
        volume=0.1,
        price=1.09,
        profit=-10.0,
        commission=0.0,
        swap=0.0,
        fee=0.0,
        reason="SL",
        position_id=8_000 + ticket,
        account_login=login,
        account_server=server,
    )


def _insert_legacy_row(path, *, login, server, ticket: int = 9001) -> None:
    """Insert directly to model old SQLite rows that bypass current validation."""
    with sqlite3.connect(path) as db:
        db.execute(
            """INSERT INTO journal_events
                (timestamp, timestamp_msc, kind, symbol, side, ticket, price, volume,
                 pnl, signal, challenge, action, details, order_ticket, position_id,
                 account_login, account_server)
                VALUES (?, ?, 'deal', 'EURUSD', 'SELL', ?, 1.09, 0.1, -10,
                        '', '', 'MT5 deal OUT', 'legacy identity fixture', ?, ?, ?, ?)""",
            (1_800_000_000 + ticket, (1_800_000_000 + ticket) * 1000,
             ticket, ticket, 8_000 + ticket, login, server),
        )


def _assert_all_loss_methods_block(journal: DemoTradeJournal, watermark) -> None:
    with pytest.raises(RuntimeError, match="incomplete account identity"):
        journal.consecutive_losses(LOGIN, SERVER)
    with pytest.raises(RuntimeError, match="incomplete account identity"):
        journal.loss_streak_watermark(LOGIN, SERVER)
    with pytest.raises(RuntimeError, match="incomplete account identity"):
        journal.consecutive_losses_after(LOGIN, SERVER, watermark)


@pytest.mark.parametrize(
    ("bad_login", "bad_server"),
    [
        (-1, SERVER),              # exact current ingestion sentinel + known server
        (0, SERVER),               # non-positive legacy login
        (None, SERVER),            # NULL login with known server
        ("not-a-login", SERVER),  # non-integer SQLite storage type
        (-1, f" {SERVER} "),       # malformed whitespace variant of target server
        (LOGIN, None),             # target login with unknown server
        (LOGIN, "   "),            # target login with blank server
        (LOGIN, sqlite3.Binary(b"Practice-A")),  # non-text server storage type
        (None, None),              # fully ambiguous legacy identity
    ],
)
def test_persisted_incomplete_identity_blocks_every_loss_method_after_reopen(
    tmp_path, bad_login, bad_server
):
    path = tmp_path / "journal.sqlite3"
    original = DemoTradeJournal(path)
    watermark = original.loss_streak_watermark(LOGIN, SERVER)

    _insert_legacy_row(path, login=bad_login, server=bad_server)

    # Reopening ensures the guard is applied to durable historical rows, not
    # just to objects/data created by record_deals in the current process.
    reopened = DemoTradeJournal(path, read_only=True)
    _assert_all_loss_methods_block(reopened, watermark)


def test_missing_login_from_record_deals_with_server_blocks_loss_streak(
    tmp_path,
):
    path = tmp_path / "journal.sqlite3"
    journal = DemoTradeJournal(path)
    watermark = journal.loss_streak_watermark(LOGIN, SERVER)

    # Reproduce the prior fail-open: record_deals persisted login=None as -1,
    # while retaining the known server. This must no longer produce a clean 0.
    assert journal.record_deals((_deal(9101, login=None, server=SERVER),)) == 1
    with journal._connect() as db:
        stored_login, stored_server = db.execute(
            "SELECT account_login, account_server FROM journal_events WHERE ticket = 9101"
        ).fetchone()
    assert (stored_login, stored_server) == (-1, SERVER)

    _assert_all_loss_methods_block(DemoTradeJournal(path, read_only=True), watermark)


def test_valid_unrelated_scopes_and_other_server_unknown_login_do_not_block(
    tmp_path,
):
    path = tmp_path / "journal.sqlite3"
    journal = DemoTradeJournal(path)
    # Both records are unambiguously outside the requested account scope:
    # one is fully identified elsewhere; the other has a known different server.
    assert journal.record_deals((
        _deal(9201, login=88, server=OTHER_SERVER),
        _deal(9202, login=None, server=OTHER_SERVER),
    )) == 2

    assert journal.consecutive_losses(LOGIN, SERVER) == 0
    watermark = journal.loss_streak_watermark(LOGIN, SERVER)
    assert journal.consecutive_losses_after(LOGIN, SERVER, watermark) == 0


def test_valid_target_identity_is_not_blocked_by_valid_unrelated_account(tmp_path):
    path = tmp_path / "journal.sqlite3"
    journal = DemoTradeJournal(path)
    assert journal.record_deals((
        _deal(9301, login=LOGIN, server=SERVER),
        _deal(9302, login=88, server=OTHER_SERVER),
    )) == 2

    # These are close-only fixtures (no matching entries), so no loss is
    # counted; importantly, an unrelated fully-scoped account doesn't block.
    watermark = journal.loss_streak_watermark(LOGIN, SERVER)
    assert journal.consecutive_losses(LOGIN, SERVER) == 0
    assert journal.consecutive_losses_after(LOGIN, SERVER, watermark) == 0
