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


def parse_gateway_result(text: str) -> "TradeProjectionRequestResult":
    """Normalise a legacy gateway status string into a typed result.

    The MT5 gateway still returns human-readable strings (the UI and journal
    depend on them). This parser lets the runtime stop relying on ad-hoc
    regexes while preserving those strings for display.
    """
    import re

    raw = (text or "").strip()
    lowered = raw.lower()
    if lowered.startswith("blocked") or "no close sent" in lowered:
        return result_from_rejected(None, raw, gateway_error=raw)
    if "order_send returned no result" in lowered:
        return result_from_unknown(raw, gateway_error=raw)
    if (
        "no order sent" in lowered
        or "order_check returned no result" in lowered
        or "rejected" in lowered
        or "failed" in lowered
    ):
        retcode_match = re.search(r"retcode\s+(-?\d+)", raw, re.IGNORECASE)
        retcode = int(retcode_match.group(1)) if retcode_match else None
        return result_from_rejected(retcode, raw, gateway_error=raw)
    if "filled" in lowered or "closed" in lowered or "partially closed" in lowered:
        # An explicit "ticket N" (entry fills) always wins; "Position N"
        # covers close messages; the legacy "closed N" form is last. The old
        # single alternation matched "0" from "closed; volume 0.05." and
        # recorded a bogus broker ticket.
        ticket_match = re.search(r"\bticket\s+(\d+)", raw, re.IGNORECASE)
        position_match = re.search(r"\bposition\s+(\d+)\b", raw, re.IGNORECASE)
        closed_match = re.search(r"closed[^\d]*?(\d+)", raw, re.IGNORECASE)
        ticket = None
        for match in (ticket_match, position_match, closed_match):
            if match is not None:
                ticket = int(match.group(1))
                break
        if ticket is None:
            return result_from_unknown(
                "Order reported as filled but no broker ticket could be parsed.",
                gateway_error=raw,
            )
        # Gateway strings are human-readable prose ("volume 0.01. Risk: ...").
        # A trailing full stop must NOT be swallowed into the number: float()
        # would raise and take down the whole trading cycle. Match a strict
        # numeric token and degrade to None on anything unexpected.
        volume_match = re.search(r"volume\s+(\d+(?:\.\d+)?)", raw, re.IGNORECASE)
        price_match = re.search(r"entry\s+(\d+(?:\.\d+)?)", raw, re.IGNORECASE)

        def _as_float(match) -> float | None:
            if match is None:
                return None
            try:
                return float(match.group(1))
            except (TypeError, ValueError):
                return None

        return TradeProjectionRequestResult(
            status="filled",
            ticket=ticket,
            fill_volume=_as_float(volume_match),
            price=_as_float(price_match),
            reason=raw,
        )
    return result_from_unknown(raw, gateway_error=raw)
