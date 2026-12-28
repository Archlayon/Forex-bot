"""Offline, human-gated edge-decay CLI for the forex desk.

SAFETY BOUNDARY
---------------
This command NEVER connects to MT5, NEVER places or closes orders, NEVER
edits live source code and NEVER changes a strategy. ``--assess`` and
``--status`` are strictly read-only. The ONLY write is ``--reset``, which
requires an explicit acknowledgement and a recorded human name.

Examples
--------
    python run_edge_decay.py --status
    python run_edge_decay.py --assess
    python run_edge_decay.py --assess --account-login 123456
    python run_edge_decay.py --assess --outcomes-file outcomes.json
    python run_edge_decay.py --reset --i-understand --by "Risk Owner"

``--assess`` computes a fresh, pure assessment from realized journal
outcomes and does NOT write the demotion latch (the running coordinator
owns that). It exits with status 2 when the edge is decayed or a demotion
is already latched, so a scheduled review can alert a human.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from desk_edge_decay import (
    EdgeDecayMonitor,
    EdgeThresholds,
    TradeOutcome,
    assess_edge,
    edge_outcomes,
    format_edge_report,
)
from desk_journal import DemoTradeJournal
from desk_paths import EDGE_DECAY_STATE_PATH, JOURNAL_PATH

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DECAYED = 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Review realized edge decay and manage the demotion latch.",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--assess",
        action="store_true",
        help="Compute a fresh read-only assessment (default action).",
    )
    action.add_argument(
        "--status",
        action="store_true",
        help="Show the persisted demotion latch without recomputing anything.",
    )
    action.add_argument(
        "--reset",
        action="store_true",
        help="Clear a demotion latch. Requires --i-understand and --by.",
    )
    parser.add_argument(
        "--i-understand",
        action="store_true",
        help="Required acknowledgement for --reset.",
    )
    parser.add_argument(
        "--by",
        default="",
        help='Human name recorded with a reset, e.g. --by "Risk Owner".',
    )
    parser.add_argument(
        "--account-login",
        type=int,
        default=None,
        help="Restrict journal outcomes to one MT5 account login.",
    )
    parser.add_argument(
        "--journal-path",
        default=str(JOURNAL_PATH),
        help="Path to the demo trade journal database.",
    )
    parser.add_argument(
        "--state-path",
        default=str(EDGE_DECAY_STATE_PATH),
        help="Path to the persisted edge-decay latch.",
    )
    parser.add_argument(
        "--outcomes-file",
        default="",
        help=(
            "Optional JSON array of realized R-multiples (newest first) for "
            "offline review instead of the journal."
        ),
    )
    parser.add_argument(
        "--min-sample",
        type=int,
        default=EdgeThresholds.min_sample,
        help="Minimum closed trades before the edge can be judged.",
    )
    return parser


def _file_outcomes(path: str) -> tuple[TradeOutcome, ...]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("--outcomes-file must contain a JSON array")
    outcomes: list[TradeOutcome] = []
    for item in raw:
        if isinstance(item, (int, float)):
            value = float(item)
            outcomes.append(TradeOutcome(net_pnl=value, net_r=value))
        elif isinstance(item, dict):
            pnl = float(item.get("net_pnl", 0.0))
            net_r = item.get("net_r")
            outcomes.append(
                TradeOutcome(
                    net_pnl=pnl,
                    net_r=float(net_r) if net_r is not None else None,
                )
            )
        else:
            raise ValueError("Each outcome must be a number or an object")
    return tuple(outcomes)


def _journal_outcomes(args: argparse.Namespace) -> tuple[TradeOutcome, ...]:
    journal = DemoTradeJournal(Path(args.journal_path))
    report = journal.learning_report(100, account_login=args.account_login)
    return edge_outcomes(report.recent_trades)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    state_path = Path(args.state_path)

    if args.reset:
        if not args.i_understand or not str(args.by).strip():
            parser.error("--reset requires --i-understand and --by \"<name>\".")
        try:
            state = EdgeDecayMonitor(state_path).reset(acknowledged_by=args.by)
        except (OSError, ValueError) as error:
            print(f"Reset refused: {error}", file=sys.stderr)
            return EXIT_ERROR
        print(
            "Edge demotion cleared. This is a human decision, not a model "
            f"decision.\nReset by: {state.reset_by}\nReset at: {state.reset_at}\n"
            "Existing risk guards, kill switch and demo-forward gate are unchanged."
        )
        return EXIT_OK

    if args.status:
        state = EdgeDecayMonitor(state_path).state
        print(json.dumps(state.to_dict(), indent=2))
        return EXIT_DECAYED if state.demoted or state.corrupted else EXIT_OK

    try:
        outcomes = (
            _file_outcomes(args.outcomes_file)
            if args.outcomes_file
            else _journal_outcomes(args)
        )
        thresholds = EdgeThresholds(min_sample=args.min_sample)
        assessment = assess_edge(outcomes, thresholds=thresholds)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        print(f"Assessment failed: {error}", file=sys.stderr)
        return EXIT_ERROR

    # --assess is read-only: the state is displayed but never mutated.
    state = EdgeDecayMonitor(state_path).state
    print(format_edge_report(assessment, state))
    if state.demoted:
        print(
            "\nNOTE: a demotion is already latched. Recovery in the numbers "
            "does not clear it; use --reset with --i-understand --by."
        )
    return (
        EXIT_DECAYED
        if assessment.status == "DECAYED" or state.demoted or state.corrupted
        else EXIT_OK
    )


if __name__ == "__main__":
    raise SystemExit(main())
