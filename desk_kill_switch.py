"""Portfolio kill switch — stops new entries after consecutive losses.

The journal supplies completed-position PnL. Manual resets persist an
account-scoped event fence and millisecond cutoff: delayed pre-reset closes are
ignored, post-reset closes count, and an exact-cutoff ambiguity fails closed.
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
    reset_watermark: dict[str, int | str] | None = None
    reset_pending: bool = False


class PortfolioKillSwitch:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.status = KillSwitchStatus()
        if path and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Invalid kill-switch state shape")
                watermark = data.get("reset_watermark")
                pending = data.get("reset_pending", False)
                if watermark is not None and not self._valid_watermark(watermark):
                    raise ValueError("Invalid reset watermark")
                if not isinstance(pending, bool):
                    raise ValueError("Invalid reset-pending flag")
                self.status = KillSwitchStatus(
                    loss_stopped=data.get("loss_stopped", False),
                    loss_threshold=data.get("loss_threshold", 5),
                    consecutive_losses=data.get("consecutive_losses", 0),
                    consecutive_wins=data.get("consecutive_wins", 0),
                    spread_paused_symbols=tuple(data.get("spread_paused_symbols", [])),
                    last_updated=data.get("last_updated", int(time.time())),
                    total_losses=data.get("total_losses", 0),
                    total_wins=data.get("total_wins", 0),
                    reset_watermark=watermark,
                    reset_pending=pending,
                )
                if not isinstance(self.status.loss_stopped, bool):
                    raise ValueError("Invalid kill-switch latch")
                if (isinstance(self.status.loss_threshold, bool)
                        or not isinstance(self.status.loss_threshold, int)
                        or self.status.loss_threshold < 1):
                    raise ValueError("Invalid loss threshold")
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                # A corrupt or unreadable state must never authorize new entries.
                self.status.loss_stopped = True

    @staticmethod
    def _valid_watermark(value: object) -> bool:
        if not isinstance(value, dict):
            return False
        account = value.get("account_login")
        server = value.get("account_server")
        journal_id = value.get("journal_id")
        event_id = value.get("event_id")
        return (
            isinstance(account, int) and not isinstance(account, bool) and account > 0
            and isinstance(server, str) and bool(server.strip())
            and isinstance(journal_id, str) and bool(journal_id.strip())
            and isinstance(event_id, int) and not isinstance(event_id, bool) and event_id >= 0
            and isinstance(value.get("reset_at_msc"), int)
            and not isinstance(value.get("reset_at_msc"), bool)
            and value["reset_at_msc"] > 0
        )

    def save(self) -> None:
        """Persist state atomically; callers must block on any write error."""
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
                        "reset_watermark": self.status.reset_watermark,
                        "reset_pending": self.status.reset_pending,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            tmp.replace(self.path)

    def _save_with_fail_closed_latch(self) -> None:
        """Keep this process stopped if an updated risk state cannot be saved."""
        try:
            self.save()
        except BaseException:
            self.status.loss_stopped = True
            self.status.last_updated = int(time.time())
            raise

    @staticmethod
    def _capture_watermark(
        journal: object, account_login: int, account_server: str
    ) -> dict[str, int | str]:
        capture = getattr(journal, "loss_streak_watermark", None)
        if not callable(capture):
            raise RuntimeError("Journal cannot provide a safe reset watermark; entries remain blocked.")
        watermark = capture(account_login, account_server)
        if not PortfolioKillSwitch._valid_watermark(watermark):
            raise RuntimeError("Journal returned an invalid reset watermark; entries remain blocked.")
        return dict(watermark)

    def is_stopped(
        self,
        journal: object | None = None,
        account_login: int | None = None,
        account_server: str | None = None,
    ) -> bool:
        """Check persisted latch and full-identity completed-position losses."""
        if self.status.loss_stopped:
            return True
        if self.status.reset_pending:
            # A legacy deferred reset has no reset-time fence and cannot
            # authorize entries. An explicit journal-backed reset is required.
            return True
        watermark = self.status.reset_watermark
        if watermark is not None and (
            journal is None or account_login is None or account_server is None
        ):
            return True
        if journal is None:
            return False
        if (
            account_login is None or isinstance(account_login, bool)
            or not isinstance(account_login, int) or account_login <= 0
            or not isinstance(account_server, str) or not account_server.strip()
        ):
            return True
        try:
            watermark = self.status.reset_watermark
            if watermark is not None:
                if (
                    not self._valid_watermark(watermark)
                    or watermark["account_login"] != account_login
                    or watermark["account_server"] != account_server
                ):
                    self.status.loss_stopped = True
                    self.status.last_updated = int(time.time())
                    self.save()
                    return True
                count_after = getattr(journal, "consecutive_losses_after", None)
                if not callable(count_after):
                    return True
                journal_losses = count_after(
                    account_login, account_server, watermark,
                    limit=self.status.loss_threshold
                )
            else:
                journal_losses = journal.consecutive_losses(
                    account_login, account_server, limit=self.status.loss_threshold
                )
        except Exception:
            # Any journal/query failure means the loss streak cannot be
            # verified. Fail closed instead of letting an exception escape to
            # the runtime or authorizing an entry from incomplete history.
            return True
        if journal_losses >= self.status.loss_threshold:
            self.status.consecutive_losses = journal_losses
            self.status.loss_stopped = True
            self.status.last_updated = int(time.time())
            # Keep latch set in memory if persistence fails; the runtime boundary
            # receives the write error and must not place an order.
            self.save()
            return True
        return False

    def record_loss(self) -> None:
        """Record a losing trade; halt entries when the threshold is reached."""
        self.status.consecutive_losses += 1
        self.status.consecutive_wins = 0
        self.status.total_losses += 1
        self.status.last_updated = int(time.time())
        if self.status.consecutive_losses >= self.status.loss_threshold:
            self.status.loss_stopped = True
        self._save_with_fail_closed_latch()

    def record_win(self) -> None:
        """Record a winning trade; reset the in-memory consecutive streak."""
        self.status.consecutive_wins += 1
        self.status.consecutive_losses = 0
        self.status.total_wins += 1
        self.status.last_updated = int(time.time())
        self._save_with_fail_closed_latch()

    def reset(
        self,
        journal: object | None = None,
        account_login: int | None = None,
        account_server: str | None = None,
    ) -> None:
        """Reset only after a full-identity journal fence is captured now."""
        if (
            journal is None or account_login is None or isinstance(account_login, bool)
            or not isinstance(account_login, int) or account_login <= 0
            or not isinstance(account_server, str) or not account_server.strip()
        ):
            raise RuntimeError(
                "Kill-switch reset requires a verified journal and full account identity; entries remain blocked."
            )
        watermark = self._capture_watermark(journal, account_login, account_server)
        previous_status = replace(self.status)
        self.status.loss_stopped = False
        self.status.consecutive_losses = 0
        self.status.consecutive_wins = 0
        self.status.last_updated = int(time.time())
        self.status.reset_watermark = watermark
        self.status.reset_pending = False
        try:
            self.save()
        except BaseException:
            # A reset is effective only if its latch and fence are durable.
            self.status.__dict__.update(previous_status.__dict__)
            raise
