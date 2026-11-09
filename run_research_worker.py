"""Offline, human-gated research CLI for the forex desk.

SAFETY BOUNDARY
---------------
This command NEVER connects to MT5, NEVER places or closes orders, NEVER
edits live source code and NEVER writes the live trading config. It only
writes versioned parameter proposals into an isolated proposals directory.
A proposal needs offline statistical evidence AND an explicit human
``approve`` before it can even produce a promotion manifest. Applying any
change remains a manual human action.

Examples
--------
    python run_research_worker.py list
    python run_research_worker.py propose --strategy-id mtf_sma_baseline
    python run_research_worker.py validate <id> --outcomes-from-journal 123456
    python run_research_worker.py approve <id> --approver "Risk Owner"
    python run_research_worker.py manifest <id>

Outcomes are realized R-multiples (1.0 = one full risk unit won). They may
come from a JSON array of numbers (``--outcomes-file``) or from the local
demo trade journal (``--outcomes-from-journal``). No market data is fetched.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from desk_journal import DemoTradeJournal
from desk_paths import JOURNAL_PATH, RESEARCH_PROPOSALS_DIRECTORY
from desk_research_worker import (
    ResearchWorker,
    build_candidate_parameters,
)
from desk_strategy import BASELINE_STRATEGY

SAFETY_NOTICE = (
    "SAFETY: proposals are sandboxed. Nothing is auto-promoted, no live "
    "config/source is edited, and no orders are sent."
)


def _worker(args: argparse.Namespace) -> ResearchWorker:
    config_path = Path(args.config) if args.config else None
    return ResearchWorker(Path(args.proposals_dir), config_path=config_path)


def _outcomes(args: argparse.Namespace) -> list[float]:
    if args.outcomes_file:
        raw = json.loads(Path(args.outcomes_file).read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("--outcomes-file must contain a JSON array of numbers")
        values = [float(item) for item in raw]
    elif args.outcomes_from_journal is not None:
        journal = DemoTradeJournal(Path(args.journal_path))
        report = journal.learning_report(100, account_login=args.outcomes_from_journal)
        values = [
            float(trade.actual_net_r)
            for trade in report.recent_trades
            if trade.actual_net_r is not None
        ]
    else:
        raise ValueError(
            "Validation needs --outcomes-file or --outcomes-from-journal; "
            "there is no default synthetic evidence."
        )
    return [value for value in values if value == value and abs(value) != float("inf")]


def _cmd_list(args: argparse.Namespace) -> int:
    proposals = _worker(args).list_proposals(status=args.status)
    if not proposals:
        print("No proposals found.")
        return 0
    for proposal in proposals:
        print(
            f"{proposal.proposal_id}  {proposal.status:<10} "
            f"{proposal.strategy_id:<26} {proposal.created_at}  "
            f"{json.dumps(proposal.parameters, sort_keys=True)}"
        )
    return 0


def _cmd_propose(args: argparse.Namespace) -> int:
    worker = _worker(args)
    existing = {
        tuple(sorted(p.parameters.items()))
        for p in worker.list_proposals()
        if p.strategy_id == args.strategy_id
    }
    created = 0
    for index, parameters in enumerate(
        build_candidate_parameters(worker.current_config()), start=1
    ):
        signature = tuple(sorted(parameters.items()))
        if signature in existing:
            continue
        proposal = worker.propose(
            strategy_id=args.strategy_id,
            parameters=parameters,
            rationale=(
                f"Bounded offline grid candidate {index} derived from the "
                "frozen whitelisted configuration; requires independent "
                "walk-forward evidence before any human review."
            ),
        )
        existing.add(signature)
        created += 1
        print(f"proposed {proposal.proposal_id} {json.dumps(parameters, sort_keys=True)}")
    print(f"{created} new proposal(s). {SAFETY_NOTICE}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        values = _outcomes(args)
    except (OSError, ValueError, TypeError) as error:
        print(f"Could not load outcomes: {error}", file=sys.stderr)
        return 2
    if not values:
        print("No realized R outcomes available; validation refused.", file=sys.stderr)
        return 2
    result = _worker(args).validate(
        args.proposal_id, values, trials=args.trials
    )
    print(f"verdict={result.verdict} passed={result.passed} trades={len(values)}")
    for reason in result.reasons:
        print(f"  - {reason}")
    print(SAFETY_NOTICE)
    return 0 if result.passed else 1


def _cmd_approve(args: argparse.Namespace) -> int:
    proposal = _worker(args).approve(
        args.proposal_id, approver=args.approver
    )
    print(
        f"approved {proposal.proposal_id} by {proposal.approved_by} "
        f"at {proposal.approved_at}"
    )
    print(SAFETY_NOTICE)
    return 0


def _cmd_manifest(args: argparse.Namespace) -> int:
    manifest = _worker(args).promotion_manifest(args.proposal_id)
    print(json.dumps(manifest, indent=2, sort_keys=True, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sandboxed, human-gated offline strategy research worker."
    )
    parser.add_argument(
        "--proposals-dir",
        default=str(RESEARCH_PROPOSALS_DIRECTORY),
        help="Isolated directory for versioned proposals (never live config).",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("FOREX_RESEARCH_CONFIG") or None,
        help=(
            "Optional READ-ONLY JSON config overlay (whitelisted keys only). "
            "Defaults to FOREX_RESEARCH_CONFIG."
        ),
    )
    parser.add_argument("--journal-path", default=str(JOURNAL_PATH))
    subparsers = parser.add_subparsers(dest="command", required=True)

    listing = subparsers.add_parser("list", help="List proposals")
    listing.add_argument("--status")
    listing.set_defaults(handler=_cmd_list)

    proposing = subparsers.add_parser(
        "propose", help="Create bounded candidate proposals"
    )
    proposing.add_argument("--strategy-id", default=BASELINE_STRATEGY)
    proposing.set_defaults(handler=_cmd_propose)

    validating = subparsers.add_parser(
        "validate", help="Validate a proposal against realized R outcomes"
    )
    validating.add_argument("proposal_id")
    source = validating.add_mutually_exclusive_group(required=True)
    source.add_argument("--outcomes-file", help="JSON array of realized R values")
    source.add_argument(
        "--outcomes-from-journal",
        type=int,
        metavar="LOGIN",
        help="Read realized R from the local demo trade journal",
    )
    validating.add_argument(
        "--trials",
        type=int,
        default=1,
        help="Number of strategies tried (for deflated Sharpe / multiple testing)",
    )
    validating.set_defaults(handler=_cmd_validate)

    approving = subparsers.add_parser(
        "approve", help="Record an explicit human approval"
    )
    approving.add_argument("proposal_id")
    approving.add_argument("--approver", required=True)
    approving.set_defaults(handler=_cmd_approve)

    manifest = subparsers.add_parser(
        "manifest", help="Print the human-only promotion manifest"
    )
    manifest.add_argument("proposal_id")
    manifest.set_defaults(handler=_cmd_manifest)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, ValueError, RuntimeError, TypeError) as error:
        print(f"Research worker error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
