#!/usr/bin/env python3
"""Read-only MetaTrader 5 demo connection check. Never submits or modifies trades."""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from datetime import datetime, timezone
from typing import Any

DEFAULT_SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")


def _value(obj: Any, name: str, default: Any = None) -> Any:
    return getattr(obj, name, default) if obj is not None else default


def _masked_login(value: Any) -> str | None:
    if value is None:
        return None
    digits = str(value)
    return "*" * max(0, len(digits) - 4) + digits[-4:]


def _identity(account: Any) -> tuple[Any, Any, Any] | None:
    if account is None:
        return None
    return (
        _value(account, "login"),
        _value(account, "server"),
        _value(account, "trade_mode"),
    )


def _last_error(mt5: Any) -> str:
    try:
        return str(mt5.last_error())
    except Exception as exc:  # diagnostic only
        return f"unavailable ({type(exc).__name__})"


def _emit(result: dict[str, Any], exit_code: int) -> int:
    print(json.dumps(result, indent=2, sort_keys=True))
    return exit_code


def _quote_record(mt5: Any, symbol: str) -> dict[str, Any]:
    record: dict[str, Any] = {"symbol": symbol}
    try:
        info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
    except Exception as exc:
        record.update(status="READ_ERROR", error=type(exc).__name__)
        return record

    record["visible_in_market_watch"] = bool(_value(info, "visible", False)) if info is not None else None
    if tick is None:
        record.update(status="NO_TICK", error=_last_error(mt5))
        return record

    bid = _value(tick, "bid")
    ask = _value(tick, "ask")
    last = _value(tick, "last")
    stamp_ms = _value(tick, "time_msc")
    if not stamp_ms:
        stamp = _value(tick, "time")
        stamp_ms = int(stamp * 1000) if stamp else None

    age_seconds = None
    timestamp_utc = None
    if stamp_ms:
        age_seconds = round(max(0.0, time.time() - (float(stamp_ms) / 1000.0)), 1)
        timestamp_utc = datetime.fromtimestamp(float(stamp_ms) / 1000.0, timezone.utc).isoformat()

    record.update(
        status="TICK_READ",
        bid=bid,
        ask=ask,
        last=last,
        tick_time_utc=timestamp_utc,
        age_seconds=age_seconds,
        spread=(float(ask) - float(bid)) if bid is not None and ask is not None else None,
    )
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only MT5 demo account and quote check")
    parser.add_argument(
        "--symbols",
        default=",".join(DEFAULT_SYMBOLS),
        help="Comma-separated base symbols to inspect (default: EURUSD,GBPUSD,USDJPY,XAUUSD)",
    )
    args = parser.parse_args(argv)
    requested = tuple(dict.fromkeys(part.strip().upper() for part in args.symbols.split(",") if part.strip()))
    if not requested:
        return _emit({"status": "BLOCKED", "reason": "No symbols were provided.", "orders_sent": 0}, 2)

    if sys.platform != "win32":
        return _emit(
            {
                "status": "BLOCKED",
                "reason": "Run this check on Windows beside the logged-in MetaTrader 5 terminal.",
                "host_platform": platform.system(),
                "orders_sent": 0,
            },
            2,
        )

    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found]
    except ImportError:
        return _emit(
            {
                "status": "BLOCKED",
                "reason": "The MetaTrader5 Python package is unavailable in this Python environment.",
                "host_platform": platform.system(),
                "orders_sent": 0,
            },
            2,
        )

    initialized = False
    try:
        if not mt5.initialize():
            return _emit(
                {
                    "status": "BLOCKED",
                    "reason": "MetaTrader 5 initialize() failed.",
                    "mt5_error": _last_error(mt5),
                    "orders_sent": 0,
                },
                3,
            )
        initialized = True

        terminal = mt5.terminal_info()
        account_before = mt5.account_info()
        connected = bool(_value(terminal, "connected", False))
        if terminal is None or account_before is None or not connected:
            return _emit(
                {
                    "status": "BLOCKED",
                    "reason": "Terminal connection or account information is unavailable.",
                    "terminal_connected": connected,
                    "mt5_error": _last_error(mt5),
                    "orders_sent": 0,
                },
                4,
            )

        demo_mode = getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", None)
        account_mode_value = _value(account_before, "trade_mode")
        if demo_mode is None:
            mode_label = "UNKNOWN"
            is_demo = False
        else:
            is_demo = account_mode_value == demo_mode
            mode_label = "DEMO" if is_demo else "NOT_DEMO"

        try:
            all_symbols = mt5.symbols_get() or ()
            available_names = sorted(
                {
                    str(_value(item, "name", "")).strip()
                    for item in all_symbols
                    if str(_value(item, "name", "")).strip()
                }
            )
        except Exception:
            available_names = []

        quote_rows: list[dict[str, Any]] = []
        for base in requested:
            candidates = [name for name in available_names if name.upper().startswith(base)]
            if not candidates:
                try:
                    if mt5.symbol_info(base) is not None:
                        candidates = [base]
                except Exception:
                    candidates = []
            if not candidates:
                quote_rows.append({"base_symbol": base, "status": "SYMBOL_NOT_FOUND", "candidates": []})
                continue
            quote_rows.append(
                {
                    "base_symbol": base,
                    "status": "CANDIDATES_FOUND" if len(candidates) > 1 else "ONE_CANDIDATE",
                    "candidates": [_quote_record(mt5, name) for name in candidates[:8]],
                    "candidate_count": len(candidates),
                    "truncated": len(candidates) > 8,
                }
            )

        account_after = mt5.account_info()
        stable = _identity(account_before) is not None and _identity(account_before) == _identity(account_after)
        quote_count = sum(
            1
            for row in quote_rows
            for item in row.get("candidates", [])
            if item.get("status") == "TICK_READ"
        )
        if not is_demo:
            status = "BLOCKED_NOT_DEMO"
            exit_code = 5
        elif not stable:
            status = "BLOCKED_ACCOUNT_IDENTITY_CHANGED"
            exit_code = 6
        elif quote_count:
            status = "CONNECTED_DEMO_READ_ONLY"
            exit_code = 0
        else:
            status = "CONNECTED_DEMO_NO_QUOTES"
            exit_code = 0

        result = {
            "status": status,
            "host_platform": platform.system(),
            "terminal_connected": connected,
            "account": {
                "login_masked": _masked_login(_value(account_before, "login")),
                "server": _value(account_before, "server"),
                "mode": mode_label,
                "currency": _value(account_before, "currency"),
                "identity_stable_during_check": stable,
            },
            "quotes_available": quote_count,
            "symbols": quote_rows,
            "orders_sent": 0,
            "account_switched": False,
            "credentials_supplied_by_script": False,
        }
        return _emit(result, exit_code)
    except Exception as exc:
        return _emit(
            {
                "status": "CHECK_ERROR",
                "reason": f"{type(exc).__name__}: {exc}",
                "orders_sent": 0,
            },
            7,
        )
    finally:
        if initialized:
            try:
                mt5.shutdown()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
