"""Bounded, sandboxed self-improvement layer for the MetaTrader5 forex desk.

SAFETY BOUNDARY
---------------
A fully autonomous bot that rewrites its own live trading source is unsafe.
This module implements a deliberately *bounded* research worker instead:

* The worker only ever writes versioned :class:`ParameterProposal` JSON records
  into an isolated ``proposals_dir``.  It NEVER edits live trading code, the
  live config file, or any file inside the project's source directory.
* Every proposal is validated *offline* against an explicit statistical
  evidence gate (``desk_evidence.analyze_evidence``) using supplied trade
  outcomes.  No MT5 connection, no network, and no generated-code execution is
  involved.
* A proposal only becomes promotable after an explicit, recorded HUMAN
  approval (``approve``).  The worker NEVER auto-promotes: even an approved
  proposal merely yields a :meth:`ResearchWorker.promotion_manifest` that tells
  a human what to do by hand.  Applying any change remains a human act.

The module is pure standard library and has no side effects at import time.
The heavy backtester (``desk_backtest``) is intentionally NOT imported; the
evidence function is an injectable callable (``ResearchWorker.evidence_fn``),
so callers can supply synthetic outcomes / reports for deterministic offline
tests without requiring real market data.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Sequence

from desk_evidence import analyze_evidence
from desk_strategy import (
    ATR_PERIOD,
    FAST_PERIOD,
    SLOW_PERIOD,
    STOP_ATR_MULTIPLIER,
)

__all__ = [
    "SAFE_PARAMETER_BOUNDS",
    "ParameterProposal",
    "ValidationResult",
    "ResearchWorker",
    "build_candidate_parameters",
    "compute_proposal_id",
]


# --------------------------------------------------------------------------- #
# Sandbox boundary: the ONLY numeric knobs a proposal may ever touch.
# --------------------------------------------------------------------------- #

SAFE_PARAMETER_BOUNDS: dict[str, tuple[float, float]] = {
    "fast_period": (4.0, 20.0),
    "slow_period": (15.0, 80.0),
    "atr_period": (5.0, 40.0),
    "stop_atr_multiplier": (0.5, 3.0),
    "reward_risk": (0.5, 5.0),
    "risk_percent": (0.05, 1.0),
}

# Frozen default config, derived from desk_strategy constants.  The two extra
# knobs (reward_risk, risk_percent) get conservative in-bounds defaults.
_DEFAULT_CONFIG: dict[str, float] = {
    "fast_period": float(FAST_PERIOD),
    "slow_period": float(SLOW_PERIOD),
    "atr_period": float(ATR_PERIOD),
    "stop_atr_multiplier": float(STOP_ATR_MULTIPLIER),
    "reward_risk": 2.0,
    "risk_percent": 0.5,
}

# Statuses that represent a decided proposal and must not be re-validated.
_TERMINAL_STATUSES = frozenset({"validated", "rejected", "approved", "promoted"})

# Verdict wording is handled defensively because different evidence backends
# may use "supported"/"profitable"/"edge"/"qualified"/... rather than a single
# canonical string.  Negative tokens are checked first so that e.g.
# "unsupported" or "no edge" can never be mistaken for a positive edge.
_NEGATIVE_VERDICT_TOKENS = (
    "insufficient", "inconclusive", "reject", "unsupported", "no edge",
    "fail", "negative", "declin", "weak", "unknown", "none", "n/a",
)
_POSITIVE_VERDICT_TOKENS = (
    "supported", "profitable", "qualified", "edge", "positive",
    "pass", "accept", "approved", "validated", "promot", "favourable",
    "favorable",
)


# --------------------------------------------------------------------------- #
# Public data structures
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class ParameterProposal:
    proposal_id: str
    created_at: str
    strategy_id: str
    parameters: dict[str, float]
    parent_config_hash: str
    rationale: str
    status: str                 # proposed | validated | rejected | approved | promoted
    evidence: dict[str, object] | None = None
    approved_by: str | None = None
    approved_at: str | None = None


@dataclass(frozen=True)
class ValidationResult:
    passed: bool
    verdict: str
    reasons: tuple[str, ...]
    evidence: dict[str, object]


# --------------------------------------------------------------------------- #
# Small pure helpers
# --------------------------------------------------------------------------- #

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _read_json(path: Path) -> object | None:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return None


def _config_hash(config: Mapping[str, float]) -> str:
    """Stable SHA-256 of a config serialised with sorted keys."""
    return hashlib.sha256(
        json.dumps(dict(config), sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def compute_proposal_id(
    strategy_id: str,
    parameters: Mapping[str, float],
    rationale: str,
    parent_config_hash: str,
    created_at: str,
) -> str:
    """Deterministic, content-addressed id (short sha256, 16 hex chars)."""
    material = json.dumps(
        {
            "strategy_id": strategy_id,
            "parameters": dict(sorted(parameters.items())),
            "rationale": rationale,
            "parent_config_hash": parent_config_hash,
            "created_at": created_at,
        },
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:16]


def _verdict_is_positive(verdict: object) -> bool:
    if not isinstance(verdict, str) or not verdict.strip():
        return False
    value = verdict.strip().lower()
    if any(token in value for token in _NEGATIVE_VERDICT_TOKENS):
        return False
    return any(token in value for token in _POSITIVE_VERDICT_TOKENS)


def _coerce_evidence(result: object) -> dict[str, object]:
    """Normalise an EvidenceReport / dict / namespace into a plain dict."""
    if isinstance(result, dict):
        return dict(result)
    if is_dataclass(result):
        return dict(asdict(result))
    return dict(vars(result))


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _clamp(key: str, value: float) -> float:
    low, high = SAFE_PARAMETER_BOUNDS[key]
    return min(max(value, low), high)


# --------------------------------------------------------------------------- #
# Research worker
# --------------------------------------------------------------------------- #

class ResearchWorker:
    """Proposes, validates, and (with human approval) describes parameter changes.

    ``evidence_fn`` and ``clock`` are injectable so tests can supply synthetic
    outcomes / fixed timestamps without any MT5 data or wall-clock flakiness.
    Neither changes the promise: the worker writes only into ``proposals_dir``.
    """

    def __init__(self, proposals_dir: Path, *, config_path: Path | None = None):
        self.proposals_dir = Path(proposals_dir)
        self.config_path = Path(config_path) if config_path is not None else None
        self.evidence_fn: Callable[..., object] = analyze_evidence
        self.clock: Callable[[], datetime] = _utc_now

    # -- config ------------------------------------------------------------- #

    def current_config(self) -> dict[str, float]:
        """Frozen defaults, optionally overlaid by a JSON config file.

        Only whitelisted keys are considered; unknown keys in the file are
        silently ignored and invalid (non-finite / out-of-bounds) known values
        fall back to the default without raising.  This method NEVER writes.
        """
        config = dict(_DEFAULT_CONFIG)
        if self.config_path is not None and self.config_path.exists():
            raw = _read_json(self.config_path)
            if isinstance(raw, dict):
                for key, (low, high) in SAFE_PARAMETER_BOUNDS.items():
                    if key not in raw:
                        continue
                    number = _number(raw[key])
                    if number is not None and low <= number <= high:
                        config[key] = number
        return config

    def _parent_hash(self) -> str:
        return _config_hash(self.current_config())

    # -- persistence -------------------------------------------------------- #

    def _proposal_path(self, proposal_id: str) -> Path:
        if (
            not isinstance(proposal_id, str)
            or not proposal_id
            or proposal_id.startswith(".")
            or "/" in proposal_id
            or "\\" in proposal_id
        ):
            raise ValueError(f"Invalid proposal id: {proposal_id!r}")
        return self.proposals_dir / f"{proposal_id}.json"

    def _write_proposal(self, proposal: ParameterProposal) -> None:
        self.proposals_dir.mkdir(parents=True, exist_ok=True)
        target = self._proposal_path(proposal.proposal_id)
        tmp = self.proposals_dir / f".{proposal.proposal_id}.tmp"
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(asdict(proposal), fh, sort_keys=True, default=str, indent=2)
        tmp.replace(target)  # atomic on the same filesystem

    def _load_proposal(self, path: Path) -> ParameterProposal | None:
        """Tolerant loader: skip malformed / unexpected files with no exception."""
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return None
            params = {
                str(key): float(value)
                for key, value in dict(data["parameters"]).items()
            }
            evidence = data.get("evidence")
            return ParameterProposal(
                proposal_id=str(data["proposal_id"]),
                created_at=str(data["created_at"]),
                strategy_id=str(data["strategy_id"]),
                parameters=params,
                parent_config_hash=str(data["parent_config_hash"]),
                rationale=str(data["rationale"]),
                status=str(data["status"]),
                evidence=dict(evidence) if isinstance(evidence, dict) else None,
                approved_by=(
                    str(data["approved_by"])
                    if data.get("approved_by") is not None
                    else None
                ),
                approved_at=(
                    str(data["approved_at"])
                    if data.get("approved_at") is not None
                    else None
                ),
            )
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None

    def _require(self, proposal_id: str) -> ParameterProposal:
        proposal = self._load_proposal(self._proposal_path(proposal_id))
        if proposal is None:
            raise RuntimeError(f"Unknown or unreadable proposal id: {proposal_id}")
        return proposal

    # -- proposal lifecycle ------------------------------------------------- #

    def propose(
        self,
        *,
        strategy_id: str,
        parameters: dict[str, float],
        rationale: str,
    ) -> ParameterProposal:
        if not isinstance(strategy_id, str) or not strategy_id.strip():
            raise ValueError("strategy_id must be a non-empty string")
        if not isinstance(parameters, Mapping):
            raise ValueError("parameters must be a mapping of numeric knobs")
        if not isinstance(rationale, str):
            raise ValueError("rationale must be a string")

        # Hard sandbox boundary: reject ANY key outside the whitelist, plus any
        # non-finite or out-of-bounds value.
        clean: dict[str, float] = {}
        for key, value in parameters.items():
            if key not in SAFE_PARAMETER_BOUNDS:
                raise ValueError(
                    f"Unknown parameter '{key}': proposals are sandboxed to "
                    f"SAFE_PARAMETER_BOUNDS {sorted(SAFE_PARAMETER_BOUNDS)} only"
                )
            number = _number(value)
            if number is None:
                raise ValueError(
                    f"Parameter '{key}' must be a finite number, got {value!r}"
                )
            low, high = SAFE_PARAMETER_BOUNDS[key]
            if not (low <= number <= high):
                raise ValueError(
                    f"Parameter '{key}'={number} is out of bounds "
                    f"[{low}, {high}]"
                )
            clean[key] = number

        # Relationship check against the effective config (proposed values
        # overlaid on the current live config for any omitted knobs).
        effective = dict(self.current_config())
        effective.update(clean)
        if effective["fast_period"] >= effective["slow_period"]:
            raise ValueError(
                "fast_period must be < slow_period "
                f"(got fast={effective['fast_period']}, "
                f"slow={effective['slow_period']})"
            )

        clean = dict(sorted(clean.items()))
        created_at = self.clock().isoformat()
        parent_hash = self._parent_hash()
        proposal_id = compute_proposal_id(
            strategy_id, clean, rationale, parent_hash, created_at
        )
        proposal = ParameterProposal(
            proposal_id=proposal_id,
            created_at=created_at,
            strategy_id=strategy_id,
            parameters=clean,
            parent_config_hash=parent_hash,
            rationale=rationale,
            status="proposed",
        )
        self._write_proposal(proposal)
        return proposal

    def validate(
        self,
        proposal_id: str,
        outcomes: Sequence[float],
        *,
        trials: int = 1,
    ) -> ValidationResult:
        proposal = self._require(proposal_id)
        if proposal.status in _TERMINAL_STATUSES:
            raise RuntimeError(
                f"Proposal {proposal_id} is already '{proposal.status}'; "
                "validation is a one-shot transition from 'proposed'"
            )

        report = self.evidence_fn(tuple(outcomes), trials=trials)
        evidence = _coerce_evidence(report)

        reasons: list[str] = []
        verdict = str(evidence.get("verdict", ""))
        if not _verdict_is_positive(verdict):
            reasons.append(
                f"evidence verdict '{verdict}' does not indicate a "
                "positive/qualified edge"
            )

        expectancy = _number(evidence.get("expectancy_r"))
        if expectancy is None or expectancy <= 0:
            reasons.append("expectancy_r must be > 0")

        trades = _number(evidence.get("trades"))
        if trades is None or trades < 30:
            reasons.append("trades must be >= 30")

        ci_low = evidence.get("bootstrap_ci_low")
        if ci_low is not None:
            value = _number(ci_low)
            if value is None or value <= 0:
                reasons.append("bootstrap_ci_low must be None or > 0")

        p_value = evidence.get("p_value")
        if p_value is not None:
            value = _number(p_value)
            if value is None or value >= 0.05:
                reasons.append("p_value must be None or < 0.05")

        ruin = evidence.get("monte_carlo_ruin_probability")
        if ruin is not None:
            value = _number(ruin)
            if value is None or value >= 0.05:
                reasons.append(
                    "monte_carlo_ruin_probability must be None or < 0.05"
                )

        passed = not reasons
        if passed:
            reasons.append(
                "All statistical evidence gates cleared (positive verdict, "
                "expectancy>0, trades>=30, CI low>0, p<0.05, ruin<0.05)"
            )

        result = ValidationResult(
            passed=passed,
            verdict="validated" if passed else "rejected",
            reasons=tuple(reasons),
            evidence=evidence,
        )
        updated = replace(
            proposal,
            status="validated" if passed else "rejected",
            evidence=evidence,
        )
        self._write_proposal(updated)
        return result

    def approve(self, proposal_id: str, *, approver: str) -> ParameterProposal:
        if not isinstance(approver, str) or not approver.strip():
            raise ValueError("approver must be a non-empty string")
        proposal = self._require(proposal_id)
        if proposal.status != "validated":
            raise RuntimeError(
                f"Proposal {proposal_id} is '{proposal.status}', not "
                "'validated'; a rejected / unvalidated proposal can never be "
                "approved"
            )
        approved = replace(
            proposal,
            status="approved",
            approved_by=approver.strip(),
            approved_at=self.clock().isoformat(),
        )
        self._write_proposal(approved)
        return approved

    def promotion_manifest(self, proposal_id: str) -> dict[str, object]:
        proposal = self._require(proposal_id)
        if proposal.status != "approved":
            raise RuntimeError(
                f"Proposal {proposal_id} is '{proposal.status}', not "
                "'approved'; only an approved proposal has a promotion manifest"
            )

        current = self.current_config()
        parameter_diff: dict[str, object] = {}
        for key in sorted(set(current) | set(proposal.parameters)):
            before = current.get(key)
            after = proposal.parameters.get(key)
            if before != after:
                parameter_diff[key] = {"current": before, "proposed": after}

        evidence = proposal.evidence or {}
        evidence_verdict = evidence.get("verdict")
        config_path = str(self.config_path) if self.config_path is not None else None

        return {
            "proposal_id": proposal.proposal_id,
            "strategy_id": proposal.strategy_id,
            "created_at": proposal.created_at,
            "approved_by": proposal.approved_by,
            "approved_at": proposal.approved_at,
            "config_path": config_path,
            "current_config": dict(current),
            "proposed_parameters": dict(proposal.parameters),
            "parameter_diff": parameter_diff,
            "evidence_verdict": evidence_verdict,
            "evidence": dict(evidence),
            "requires_human_review": True,
            "auto_promotion": False,
            "note": (
                "This worker NEVER edits live source or config and NEVER "
                "auto-promotes. Every step below is a HUMAN action."
            ),
            "steps": [
                "1. A human risk owner independently reviews this manifest, "
                "the parameter_diff, and the recorded statistical evidence.",
                "2. Reproduce the offline backtest / evidence with real broker "
                "data on a DEMO account; do not trust in-sample results alone.",
                "3. Obtain an explicit, recorded human sign-off (approve() "
                "records approver + timestamp; this manifest does not).",
                "4. MANUALLY edit the live config file (config_path above) "
                "with the proposed parameters, or reject the proposal.",
                "5. Restart the trading desk and monitor demo-forward results "
                "under the existing governance / kill-switch controls.",
                "6. If anything looks wrong, revert the config by hand. No "
                "part of this module will apply or revert changes for you.",
            ],
        }

    def list_proposals(
        self, *, status: str | None = None
    ) -> tuple[ParameterProposal, ...]:
        proposals: list[ParameterProposal] = []
        if self.proposals_dir.exists():
            for path in self.proposals_dir.glob("*.json"):
                if path.name.startswith("."):
                    continue
                proposal = self._load_proposal(path)
                if proposal is not None:
                    proposals.append(proposal)
        proposals.sort(key=lambda p: (p.created_at, p.proposal_id))
        if status is not None:
            proposals = [p for p in proposals if p.status == status]
        return tuple(proposals)


# --------------------------------------------------------------------------- #
# Bounded "search" half of self-improvement
# --------------------------------------------------------------------------- #

def _enforce_fast_slow(config: dict[str, float]) -> dict[str, float]:
    config = {key: _clamp(key, float(config[key])) for key in SAFE_PARAMETER_BOUNDS}
    if config["fast_period"] >= config["slow_period"]:
        config["fast_period"] = _clamp(
            "fast_period", config["slow_period"] - 1.0
        )
    return config


def build_candidate_parameters(
    base: Mapping[str, float],
) -> tuple[dict[str, float], ...]:
    """Return a small deterministic grid of ~6-10 bounded parameter dicts.

    Every candidate is within SAFE_PARAMETER_BOUNDS and has
    ``fast_period < slow_period``.  The grid is finite, reproducible, and
    centred on ``base`` (falling back to frozen defaults for missing keys).
    """
    keys = list(SAFE_PARAMETER_BOUNDS)
    start: dict[str, float] = {}
    for key in keys:
        raw = base.get(key, _DEFAULT_CONFIG[key]) if isinstance(base, Mapping) else _DEFAULT_CONFIG[key]
        number = _number(raw)
        start[key] = _clamp(key, number if number is not None else _DEFAULT_CONFIG[key])
    start = _enforce_fast_slow(start)

    # A baseline plus one bounded, deterministic perturbation per knob.
    perturbations = (
        ("fast_period", -2.0),
        ("fast_period", 2.0),
        ("slow_period", -6.0),
        ("slow_period", 6.0),
        ("atr_period", -4.0),
        ("atr_period", 4.0),
        ("stop_atr_multiplier", 0.25),
        ("reward_risk", 0.5),
        ("risk_percent", 0.1),
    )

    raw_candidates: list[dict[str, float]] = [copy.deepcopy(start)]
    for key, delta in perturbations:
        candidate = copy.deepcopy(start)
        candidate[key] = _clamp(key, candidate[key] + delta)
        raw_candidates.append(candidate)

    seen: set[tuple[tuple[str, float], ...]] = set()
    result: list[dict[str, float]] = []
    for candidate in raw_candidates:
        candidate = _enforce_fast_slow(candidate)
        signature = tuple(sorted(candidate.items()))
        if signature in seen:
            continue
        seen.add(signature)
        result.append(candidate)
    return tuple(result)
