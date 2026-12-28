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


class PortfolioKillSwitch:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.status = KillSwitchStatus()
        if path and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                self.status = KillSwitchStatus(
                    loss_stopped=data.get("loss_stopped", False),
                    loss_threshold=data.get("loss_threshold", 5),
                    consecutive_losses=data.get("consecutive_losses", 0),
                    consecutive_wins=data.get("consecutive_wins", 0),
                    spread_paused_symbols=tuple(data.get("spread_paused_symbols", [])),
                    last_updated=data.get("last_updated", int(time.time())),
                    total_losses=data.get("total_losses", 0),
                    total_wins=data.get("total_wins", 0),
                )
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
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            tmp.replace(self.path)

    def is_stopped(
        self,
        journal: object | None = None,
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
            try:
                journal_losses = journal.consecutive_losses(
                    account_login, limit=self.status.loss_threshold
                )
            except (ValueError, sqlite3.Error):
                return True
            if journal_losses >= self.status.loss_threshold:
                self.status.consecutive_losses = journal_losses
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

    def reset(self) -> None:
        """Manually reset the kill switch (e.g., after review)."""
        previous_status = replace(self.status)
        self.status.loss_stopped = False
        self.status.consecutive_losses = 0
        self.status.consecutive_wins = 0
        self.status.last_updated = int(time.time())
        try:
            self.save()
        except BaseException:
            # A reset is not effective unless its cleared state is persisted.
            # Restore the existing public status object as well as its latch.
            self.status.__dict__.update(previous_status.__dict__)
            raise
