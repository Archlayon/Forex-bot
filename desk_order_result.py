"""Trade result contract.

Replaces fragile string parsing ("filled; ticket N") with a structured,
typed result that the runtime can reason about deterministically. Every
gateway order method returns a TradeProjectionRequestResult so the runtime
can distinguish submitted, accepted, partially filled, filled, rejected,
cancelled, and unknown outcomes without string matching.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TradeProjectionRequestResult:
    """Result of a trade placement request from the broker gateway.

    Attributes:
        status: One of "submitted", "accepted", "partially_filled",
            "filled", "rejected", "cancelled", "unknown".
        ticket: Broker ticket ID if one was assigned, else None.
        retcode: Broker return code if provided, else None.
        fill_volume: Filled volume if known, else None.
        price: Fill price if known, else None.
        reason: Human-readable reason describing the outcome.
        gateway_error: Raw gateway error text if the call failed, else None.
    """

    status: str
    ticket: int | None = None
    retcode: int | None = None
    fill_volume: float | None = None
    price: float | None = None
    reason: str = ""
    gateway_error: str | None = None

    @property
    def is_filled(self) -> bool:
        """True only when the broker explicitly confirmed a fill."""
        return self.status == "filled"

    @property
    def is_blocked(self) -> bool:
        """True when the order was rejected or cancelled."""
        return self.status in {"rejected", "cancelled"}

    @property
    def is_terminal(self) -> bool:
        """True when the outcome is final (filled, rejected, cancelled)."""
        return self.status in {"filled", "rejected", "cancelled"}

    @property
    def is_unknown(self) -> bool:
        """True when the outcome could not be determined."""
        return self.status == "unknown"

    def summary(self) -> str:
        """Short human-readable summary of the result."""
        if self.ticket is not None:
            return f"{self.status} ticket={self.ticket} {self.reason}".strip()
        return f"{self.status} {self.reason}".strip()


def result_from_filled(ticket: int, fill_volume: float, price: float, reason: str = "") -> "TradeProjectionRequestResult":
    """Build a filled result."""
    return TradeProjectionRequestResult(
        status="filled",
        ticket=ticket,
        fill_volume=fill_volume,
        price=price,
        reason=reason,
    )


def result_from_rejected(retcode: int | None, reason: str, gateway_error: str | None = None) -> "TradeProjectionRequestResult":
    """Build a rejected result."""
    return TradeProjectionRequestResult(
        status="rejected",
        retcode=retcode,
        reason=reason,
        gateway_error=gateway_error,
    )


def result_from_unknown(reason: str, gateway_error: str | None = None) -> "TradeProjectionRequestResult":
    """Build an unknown-result result."""
    return TradeProjectionRequestResult(
        status="unknown",
        reason=reason,
        gateway_error=gateway_error,
    )
