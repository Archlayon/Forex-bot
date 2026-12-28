"""Portfolio kill switch — stops all new entries after consecutive losses.

Tracks consecutive losing trades and halts new order placement when the
configured loss threshold is reached. The kill switch is checked before every
order placement and persists state to disk so it survives restarts.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol


class LossStreakJournal(Protocol):
    def consecutive_losses(
        self,
        account_login: int,
        limit: int = 3,
        *,
        after_cursor: tuple[int, int] | None = None,
    ) -> int: ...

    def latest_closed_position_cursor(
        self, account_login: int
    ) -> tuple[int, int] | None: ...


@dataclass
class KillSwitchStatus:
    loss_stopped: bool = False
    loss_threshold: int = 5
    consecutive_losses: int = 0
    consecutive_wins: int = 0
    spread_paused_symbols: tuple[str, ...] = ()
    last_updated: int = field(default_factory=lambda: int(time.time()))
    total_losses: int = 0
    total_wins: int = 0
    journal_loss_reset_cursor: tuple[int, int] | None = None
    journal_loss_reset_account: int | None = None


class PortfolioKillSwitch:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.status = KillSwitchStatus()
        if path and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                reset_cursor = data.get("journal_loss_reset_cursor")
                if reset_cursor is not None:
                    if (
                        not isinstance(reset_cursor, list)
                        or len(reset_cursor) != 2
                        or any(
                            isinstance(value, bool) or not isinstance(value, int)
                            for value in reset_cursor
                        )
                        or reset_cursor[0] < 0
                        or reset_cursor[1] <= 0
                    ):
                        self.status.loss_stopped = True
                        reset_cursor = None
                    else:
                        reset_cursor = tuple(reset_cursor)
                self.status = KillSwitchStatus(
                    loss_stopped=data.get("loss_stopped", False),
                    loss_threshold=data.get("loss_threshold", 5),
                    consecutive_losses=data.get("consecutive_losses", 0),
                    consecutive_wins=data.get("consecutive_wins", 0),
                    spread_paused_symbols=tuple(data.get("spread_paused_symbols", [])),
                    last_updated=data.get("last_updated", int(time.time())),
                    total_losses=data.get("total_losses", 0),
                    total_wins=data.get("total_wins", 0),
                    journal_loss_reset_cursor=reset_cursor,
                    journal_loss_reset_account=data.get(
                        "journal_loss_reset_account"
                    ),
                )
                if reset_cursor is None and data.get("journal_loss_reset_cursor") is not None:
                    self.status.loss_stopped = True
            except (OSError, json.JSONDecodeError):
                # Fail closed: an unreadable or corrupt state file blocks entries.
                self.status.loss_stopped = True

    def save(self) -> None:
        """Persist the latch atomically; callers must block on any write error."""
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "loss_stopped": self.status.loss_stopped,
                        "loss_threshold": self.status.loss_threshold,
                        "consecutive_losses": self.status.consecutive_losses,
                        "consecutive_wins": self.status.consecutive_wins,
                        "spread_paused_symbols": list(self.status.spread_paused_symbols),
                        "last_updated": self.status.last_updated,
                        "total_losses": self.status.total_losses,
                        "total_wins": self.status.total_wins,
                        "journal_loss_reset_cursor": (
                            list(self.status.journal_loss_reset_cursor)
                            if self.status.journal_loss_reset_cursor is not None
                            else None
                        ),
                        "journal_loss_reset_account": (
                            self.status.journal_loss_reset_account
                        ),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            tmp.replace(self.path)

    def is_stopped(
        self,
        journal: LossStreakJournal | None = None,
        account_login: int | None = None,
    ) -> bool:
        """Return True if new entries should be blocked.

        Checks the persisted loss-stopped latch first, then the journal's
        consecutive-loss count for the account. Fail closed: an unreadable
        journal or corrupt state file blocks entries.
        """
        if self.status.loss_stopped:
            return True
        if journal is not None and account_login is not None:
            threshold = self.status.loss_threshold
            if (
                isinstance(threshold, bool)
                or not isinstance(threshold, int)
                or not 1 <= threshold <= 100
            ):
                return True
            reset_account = self.status.journal_loss_reset_account
            if reset_account is not None and (
                isinstance(reset_account, bool)
                or not isinstance(reset_account, int)
                or reset_account <= 0
            ):
                return True
            after_cursor = None
            if reset_account == account_login:
                stored_cursor = self.status.journal_loss_reset_cursor
                if stored_cursor is not None:
                    if (
                        not isinstance(stored_cursor, tuple)
                        or len(stored_cursor) != 2
                        or any(
                            isinstance(value, bool) or not isinstance(value, int)
                            for value in stored_cursor
                        )
                        or stored_cursor[0] < 0
                        or stored_cursor[1] <= 0
                    ):
                        return True
                    after_cursor = stored_cursor
            try:
                journal_losses = journal.consecutive_losses(
                    account_login,
                    limit=threshold,
                    after_cursor=after_cursor,
                )
            except (ValueError, sqlite3.Error):
                return True
            self.status.consecutive_losses = journal_losses
            if journal_losses >= threshold:
                self.status.loss_stopped = True
                # Do not treat a failed persistence operation as a journal
                # failure: callers need the write error to reach the runtime
                # boundary, while the in-memory latch remains fail-closed.
                self.save()
                return True
        return False

    def record_loss(self) -> None:
        """Record a losing trade. Increments consecutive losses; if the
        threshold is reached, halt all new entries."""
        self.status.consecutive_losses += 1
        self.status.consecutive_wins = 0
        self.status.total_losses += 1
        self.status.last_updated = int(time.time())
        if self.status.consecutive_losses >= self.status.loss_threshold:
            self.status.loss_stopped = True
        self.save()

    def record_win(self) -> None:
        """Record a winning trade. Resets consecutive losses."""
        self.status.consecutive_wins += 1
        self.status.consecutive_losses = 0
        self.status.total_wins += 1
        self.status.last_updated = int(time.time())
        self.save()

    def reset(
        self,
        *,
        journal_loss_cursor: tuple[int, int] | None = None,
        account_login: int | None = None,
    ) -> None:
        """Manually reset the kill switch (e.g., after review)."""
        if account_login is not None and (
            isinstance(account_login, bool)
            or not isinstance(account_login, int)
            or account_login <= 0
        ):
            raise ValueError("A valid account login is required.")
        if journal_loss_cursor is not None and (
            account_login is None
            or not isinstance(journal_loss_cursor, tuple)
            or len(journal_loss_cursor) != 2
            or any(
                isinstance(value, bool) or not isinstance(value, int)
                for value in journal_loss_cursor
            )
            or journal_loss_cursor[0] < 0
            or journal_loss_cursor[1] <= 0
        ):
            raise ValueError("A valid journal cursor and account login are required.")
        previous_status = replace(self.status)
        self.status.loss_stopped = False
        self.status.consecutive_losses = 0
        self.status.consecutive_wins = 0
        self.status.journal_loss_reset_cursor = journal_loss_cursor
        self.status.journal_loss_reset_account = account_login
        self.status.last_updated = int(time.time())
        try:
            self.save()
        except BaseException:
            # A reset is not effective unless its cleared state is persisted.
            # Restore the existing public status object as well as its latch.
            self.status.__dict__.update(previous_status.__dict__)
            raise
