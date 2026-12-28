"""Offline, read-only CLI for the per-symbol strategy research playbook.

SAFETY BOUNDARY
---------------
This command NEVER connects to MT5, NEVER places or closes orders, NEVER
edits live source code and NEVER promotes a strategy. It only prints the
research catalog and the shared filter policy.

Examples
--------
    python run_strategy_playbook.py
    python run_strategy_playbook.py --symbol XAUUSD
    python run_strategy_playbook.py --symbol USDJPY --broker-offset-hours 2
    python run_strategy_playbook.py --shared-filters
    python run_strategy_playbook.py --detectors
    python run_strategy_playbook.py --json --symbol EURUSD
    python run_strategy_playbook.py --symbol EURUSD --replay bars.csv --assumed-spread 0.0001

Windows are UTC. Kampala is UTC+3; MT5 uses broker server time, so pass the
broker's UTC offset with --broker-offset-hours when reviewing session windows.
No strategy in this catalog is guaranteed or live-ready.

--replay is a SIGNAL AUDIT, not a performance backtest: it reads a caller-owned
OHLC CSV and counts BUY/SELL/WAIT per research hypothesis. It produces no PnL,
no win rate and no validation result. It never places an order.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Sequence

from desk_hypothesis_engine import (
    DETECTORS,
    detector_to_dict,
    format_detector_registry,
    registry_completeness,
)
from desk_hypothesis_replay import (
    format_replay,
    load_ohlc_csv,
    replay_symbol,
)
from desk_strategy_playbook import (
    BROKER_TIME_NOTE,
    DEFAULT_SHARED_FILTER_POLICY,
    KAMPALA_UTC_OFFSET_HOURS,
    PLAYBOOK_SYMBOLS,
    STATUS_RESEARCH_ONLY,
    TIMEZONE_NOTE,
    VALIDATION_NOTE,
    all_playbooks,
    format_shared_filter_policy,
    format_symbol_playbook,
    playbook_to_dict,
    shared_filters_to_dict,
    symbol_playbook,
)

EXIT_OK = 0
EXIT_ERROR = 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect the read-only per-symbol strategy research catalog.",
    )
    parser.add_argument(
        "--symbol",
        choices=PLAYBOOK_SYMBOLS,
        default=None,
        help="Show one symbol's playbook; the default shows all four.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the catalog and shared filter policy as JSON.",
    )
    parser.add_argument(
        "--shared-filters",
        action="store_true",
        help="Print only the shared EA filter policy and its runtime bindings.",
    )
    parser.add_argument(
        "--local-offset-hours",
        type=float,
        default=KAMPALA_UTC_OFFSET_HOURS,
        help="Local UTC offset used in displayed windows (default: Kampala UTC+3).",
    )
    parser.add_argument(
        "--broker-offset-hours",
        type=float,
        default=None,
        help="Optional broker MT5 server UTC offset used in displayed windows.",
    )
    parser.add_argument(
        "--detectors",
        action="store_true",
        help="Print the executable research detector registry (advisory only).",
    )
    parser.add_argument(
        "--replay",
        metavar="CSV",
        default=None,
        help="Offline SIGNAL AUDIT over a caller-owned OHLC CSV (NOT a backtest).",
    )
    parser.add_argument(
        "--timeframe-minutes",
        type=int,
        default=5,
        help="Bar timeframe of the replay CSV (default: M5).",
    )
    parser.add_argument(
        "--assumed-spread",
        type=float,
        default=None,
        help="Explicit spread assumption for replay when the CSV has no spread column.",
    )
    parser.add_argument(
        "--warmup-bars",
        type=int,
        default=100,
        help="Bars reserved as detector warmup before the audit starts (default: 100).",
    )
    return parser


def _validate_offsets(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    for name in ("local_offset_hours", "broker_offset_hours"):
        value = getattr(args, name)
        if value is not None and not math.isfinite(float(value)):
            parser.error(f"--{name.replace('_', '-')} must be finite.")
        if value is not None and not -14 <= float(value) <= 14:
            parser.error(f"--{name.replace('_', '-')} must be between -14 and +14 hours.")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    _validate_offsets(args, parser)

    if args.replay:
        if not args.symbol:
            parser.error("--replay requires --symbol.")
        if args.timeframe_minutes < 1:
            parser.error("--timeframe-minutes must be >= 1.")
        if args.warmup_bars < 0:
            parser.error("--warmup-bars must be non-negative.")
        try:
            data = load_ohlc_csv(args.replay)
            report = replay_symbol(
                args.symbol,
                data,
                timeframe_minutes=args.timeframe_minutes,
                broker_offset_hours=args.broker_offset_hours or 0.0,
                assumed_spread=args.assumed_spread,
                warmup_bars=args.warmup_bars,
            )
        except (OSError, ValueError, RuntimeError) as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return EXIT_ERROR
        if args.json:
            print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        else:
            print(format_replay(report))
        return EXIT_OK

    if args.detectors:
        missing, orphan = registry_completeness()
        if args.json:
            print(json.dumps(
                {
                    "status": STATUS_RESEARCH_ONLY,
                    "validation_note": VALIDATION_NOTE,
                    "advisory_only": True,
                    "missing_detectors": list(missing),
                    "orphan_detectors": list(orphan),
                    "detectors": [
                        detector_to_dict(spec) for spec in DETECTORS.values()
                    ],
                },
                indent=2,
                ensure_ascii=False,
            ))
        else:
            print(format_detector_registry())
        return EXIT_OK if not missing and not orphan else EXIT_ERROR

    playbooks = (
        (symbol_playbook(args.symbol),)
        if args.symbol
        else tuple(all_playbooks().values())
    )

    if args.json:
        payload = {
            "status": STATUS_RESEARCH_ONLY,
            "timezone_note": TIMEZONE_NOTE,
            "broker_time_note": BROKER_TIME_NOTE,
            "validation_note": VALIDATION_NOTE,
            "local_offset_hours": args.local_offset_hours,
            "broker_offset_hours": args.broker_offset_hours,
            "playbooks": [
                playbook_to_dict(
                    playbook,
                    local_offset_hours=args.local_offset_hours,
                    broker_offset_hours=args.broker_offset_hours,
                )
                for playbook in playbooks
            ],
            "shared_filters": shared_filters_to_dict(DEFAULT_SHARED_FILTER_POLICY),
            "detectors": [detector_to_dict(spec) for spec in DETECTORS.values()],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return EXIT_OK

    if args.shared_filters:
        print(format_shared_filter_policy(DEFAULT_SHARED_FILTER_POLICY))
        return EXIT_OK

    print(
        "RESEARCH CATALOG ONLY — NOT LIVE-READY\n"
        f"{VALIDATION_NOTE}\n{TIMEZONE_NOTE}\n{BROKER_TIME_NOTE}\n"
    )
    for playbook in playbooks:
        print(
            format_symbol_playbook(
                playbook,
                local_offset_hours=args.local_offset_hours,
                broker_offset_hours=args.broker_offset_hours,
            )
        )
        print()
    print(format_shared_filter_policy(DEFAULT_SHARED_FILTER_POLICY))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
