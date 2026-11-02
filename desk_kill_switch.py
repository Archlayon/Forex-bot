"""Portfolio kill switch - stub implementation."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json
import time


@dataclass
class KillSwitchStatus:
    loss_stopped: bool = False
    loss_threshold: int = 5
    consecutive_losses: int = 0
    spread_paused_symbols: tuple[str, ...] = ()
    last_updated: int = field(default_factory=lambda: int(time.time()))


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
                    spread_paused_symbols=tuple(data.get("spread_paused_symbols", [])),
                    last_updated=data.get("last_updated", int(time.time())),
                )
            except (OSError, json.JSONDecodeError):
                pass

    def save(self) -> None:
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(
                        {
                            "loss_stopped": self.status.loss_stopped,
                            "loss_threshold": self.status.loss_threshold,
                            "consecutive_losses": self.status.consecutive_losses,
                            "spread_paused_symbols": list(
                                self.status.spread_paused_symbols
                            ),
                            "last_updated": self.status.last_updated,
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                tmp.replace(self.path)
            except OSError:
                pass
