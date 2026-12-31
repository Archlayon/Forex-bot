from __future__ import annotations

import json
import math
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# This file is meant to sit beside mt5_demo.py in the project root.
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mt5_demo import MT5DemoGateway  # noqa: E402

SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")


def safe_number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def mode_name(value: Any) -> str:
    if type(value) is not int:
        return "UNKNOWN"
    return {0: "DEMO", 1: "CONTEST", 2: "REAL"}.get(value, "OTHER")


def main() -> int:
    base: dict[str, Any] = {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "python_version": platform.python_version(),
        "gateway": "MT5DemoGateway.read_snapshot",
        "requested_symbols": list(SYMBOLS),
        "orders_sent": 0,
        "account_switch_requested": False,
        "credentials_supplied_by_script": False,
        "account_login_included": False,
        "balance_or_equity_included": False,
        "market_watch_note": (
            "The gateway may make requested symbols visible in Market Watch."
        ),
    }
    try:
        snapshot = MT5DemoGateway().read_snapshot(SYMBOLS)
    except Exception as error:
        base.update(
            status="ERROR",
            error_type=type(error).__name__,
            error=str(error)[:300],
            quotes_available=0,
            quotes=[],
        )
        print(json.dumps(base, indent=2, sort_keys=True, allow_nan=False))
        return 1

    account = snapshot.account
    if account is None:
        base.update(
            status="NO_ACCOUNT",
            quotes_available=0,
            quotes=[],
        )
        print(json.dumps(base, indent=2, sort_keys=True, allow_nan=False))
        return 2

    account_mode = mode_name(account.trade_mode)
    quote_rows: list[dict[str, Any]] = []
    for pair in snapshot.pairs:
        bid = safe_number(pair.bid)
        ask = safe_number(pair.ask)
        spread = safe_number(pair.spread)
        tick_read = (
            bid is not None
            and ask is not None
            and bid > 0
            and ask > 0
            and bid <= ask
        )
        quote_rows.append(
            {
                "requested_symbol": pair.requested_symbol,
                "resolved_symbol": pair.symbol,
                "tick_read": tick_read,
                "bid": bid,
                "ask": ask,
                "spread": spread,
                "pair_snapshot_error": pair.error,
            }
        )

    quotes_available = sum(1 for row in quote_rows if row["tick_read"])
    if account_mode != "DEMO":
        status = "CONNECTED_NON_DEMO_READ_ONLY"
        exit_code = 3
    elif quotes_available == len(SYMBOLS):
        status = "CONNECTED_DEMO_READ_ONLY"
        exit_code = 0
    else:
        status = "DEMO_CONNECTED_PARTIAL_QUOTES"
        exit_code = 2

    base.update(
        status=status,
        account_mode=account_mode,
        account_server=str(account.server),
        account_currency=str(account.currency),
        quotes_available=quotes_available,
        quotes=quote_rows,
    )
    print(json.dumps(base, indent=2, sort_keys=True, allow_nan=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
