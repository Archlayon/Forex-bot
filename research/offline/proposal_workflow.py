"""End-to-end, bounded AI parameter proposal workflow for offline FX research.

The workflow first runs the existing controller on a finite base grid using a
throwaway ledger, derives a five-number TRAINING-window-only summary, asks the
existing ai_proposals API for parameter suggestions, then expands the finite
controller SearchSpace and runs the durable development search. Aggregate metrics
are candidate-window evaluations, not unique bars or a combined portfolio. It
never calls freeze_best() or evaluate_final_holdout(). A small adjacent JSON
receipt records the summary, bounded budget, provider identity and exact result;
its checksum detects accidental corruption but is not an adversarial signature.

No code from a provider is accepted or executed. If a provider is supplied, the
caller must explicitly set ``allow_trusted_external_process=True``. A configured
JsonCLIProvider invokes a TRUSTED external process; that process is NOT OS
sandboxed and retains the OS user's filesystem/network access. This module does
not create OS isolation, call a broker, or make network calls itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import research_controller as controller_api
import research_engine as engine
from ai_proposals import (
    DevelopmentSummary,
    JsonCLIProvider,
    JSONProposalProvider,
    ProposalError,
    ProposalLimits,
    propose_strategies,
)

EXTERNAL_PROCESS_NOTICE = (
    "TRUSTED external provider process explicitly opted in; it is NOT OS sandboxed "
    "and retains the OS user's filesystem and network access."
)
FALLBACK_NOTICE = (
    "Deterministic provider-free fallback; no external process was invoked."
)
SUMMARY_SEMANTICS = {
    "scope": "training windows only; validation and holdout are excluded",
    "bars_tested": "sum across baseline-candidate by training-window evaluations; not unique market bars",
    "trade_count": "sum of trades across baseline-candidate by training-window evaluations",
    "final_equity": "median ending equity across baseline-candidate by training-window evaluations; not one combined portfolio",
    "max_drawdown": "maximum drawdown across baseline-candidate by training-window evaluations; not one combined equity path",
    "max_drawdown_fraction": "maximum drawdown fraction across baseline-candidate by training-window evaluations; not one combined equity path",
}
_RECEIPT_VERSION = 1
_MAX_RECEIPT_BYTES = 65_536
_MAX_PROVIDER_IDENTITY_BYTES = 128 * 1024 * 1024


class ProposalWorkflowError(RuntimeError):
    """Workflow could not safely complete within the declared bounds."""


class DeterministicFallbackProvider:
    """Provider-free, repeatable parameter suggestions honoring request bounds."""

    def __init__(
        self,
        allow_short_values: tuple[bool, ...] = (False, True),
        seed_proposal: dict[str, int | bool] | None = None,
    ):
        if not allow_short_values or any(
            type(value) is not bool for value in allow_short_values
        ):
            raise ValueError("allow_short_values must contain booleans")
        self.allow_short_values = tuple(allow_short_values)
        self.seed_proposal = seed_proposal

    def generate(
        self, request_json: bytes, *, timeout_seconds: float, max_stdout_bytes: int
    ) -> bytes:
        # Resource arguments are part of the provider contract; this pure local
        # provider does no blocking or unbounded work.
        del timeout_seconds, max_stdout_bytes
        try:
            request = json.loads(request_json.decode("utf-8"))
            bounds = request["parameter_bounds"]
            count = request["max_proposals"]
            fast_lo, fast_hi = bounds["fast_period"]
            slow_lo, slow_hi = bounds["slow_period"]
            request_shorts = bounds["allow_short"]
            if (
                not isinstance(request_shorts, list)
                or any(type(value) is not bool for value in request_shorts)
                or any(value not in request_shorts for value in self.allow_short_values)
            ):
                raise ProposalError(
                    "fallback allow_short choices exceed request bounds"
                )
            shorts = list(self.allow_short_values)
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            raise ProposalError("fallback received an invalid request") from exc
        if type(count) is not int or count < 1:
            raise ProposalError("no proposal capacity remains")
        if (
            not isinstance(shorts, list)
            or not shorts
            or any(type(value) is not bool for value in shorts)
        ):
            raise ProposalError("fallback received invalid allow_short bounds")

        # Pick small, deterministic values, which keeps the fallback useful for
        # expanding ordinary grids without searching large numeric ranges.
        found = []
        if self.seed_proposal is not None:
            seed = self.seed_proposal
            if (
                set(seed) != {"fast_period", "slow_period", "allow_short"}
                or type(seed["fast_period"]) is not int
                or type(seed["slow_period"]) is not int
                or type(seed["allow_short"]) is not bool
                or not fast_lo <= seed["fast_period"] <= fast_hi
                or not slow_lo <= seed["slow_period"] <= slow_hi
                or seed["fast_period"] >= seed["slow_period"]
                or seed["allow_short"] not in shorts
            ):
                raise ProposalError(
                    "fallback seed is outside configured proposal bounds"
                )
            found.append(dict(seed))
        seen = set()
        fast_stop = min(fast_hi, fast_lo + count - 1)
        for fast in range(fast_lo, fast_stop + 1):
            if found:
                break
            slow = max(slow_lo, fast + 1)
            if slow > slow_hi:
                continue
            for short in shorts:
                item = {"fast_period": fast, "slow_period": slow, "allow_short": short}
                key = (fast, slow, short)
                if key not in seen:
                    seen.add(key)
                    found.append(item)
                if len(found) >= count:
                    break
            if len(found) >= count:
                break
        if not found:
            raise ProposalError("no valid bounded fallback proposal exists")
        return json.dumps({"proposals": found}, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class ProposalWorkflowResult:
    """Results of development-only proposal and search; holdout remains untouched."""

    controller: controller_api.ResearchController
    development_summary: DevelopmentSummary
    proposals: tuple[dict[str, int | bool], ...]
    proposal_source: str
    provider_notice: str
    search_space: controller_api.SearchSpace
    baseline_candidate_count: int
    final_candidate_count: int
    candidate_evaluation_budget: int
    total_candidate_evaluations: int
    search_report: dict
    summary_semantics: dict[str, str]
    proposal_receipt_path: str
    proposal_receipt_sha256: str
    holdout_evaluated: bool = False


def _controller_kwargs(
    *,
    search_space,
    constraints,
    backtest_config,
    train_fraction,
    validation_fraction,
    windows_per_split,
    stress_cases,
):
    return {
        "search_space": search_space,
        "constraints": constraints,
        "backtest_config": backtest_config,
        "train_fraction": train_fraction,
        "validation_fraction": validation_fraction,
        "windows_per_split": windows_per_split,
        "stress_cases": stress_cases,
    }


def _summary_from_development(search_result: dict) -> DevelopmentSummary:
    """Summarize training-window evaluations only; validation is selection data."""
    try:
        results = search_result["results"]
        windows = [
            window
            for trial in results
            for window in trial["windows"]
            if window.get("role") == "training_data"
        ]
        if not windows:
            raise ValueError("no training windows")
        bars_tested = sum(window["bars"] for window in windows)
        trade_count = sum(window["trades"] for window in windows)
        final_equity = statistics.median(window["final_equity"] for window in windows)
        max_drawdown = max(window["max_drawdown"] for window in windows)
        max_drawdown_fraction = max(
            window["max_drawdown_fraction"] for window in windows
        )
        return DevelopmentSummary(
            bars_tested=bars_tested,
            trade_count=trade_count,
            final_equity=float(final_equity),
            max_drawdown=float(max_drawdown),
            max_drawdown_fraction=float(max_drawdown_fraction),
        )
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ProposalWorkflowError(
            "could not derive a valid training-only summary"
        ) from exc


def _provider_identity(provider: JSONProposalProvider | None) -> dict[str, str | int]:
    """Return a secret-free identity; arbitrary providers can only be class-identified."""
    if provider is None:
        return {"kind": "deterministic_fallback", "version": "1"}
    cls = type(provider)
    identity: dict[str, str | int] = {
        "kind": "python_provider",
        "class": f"{cls.__module__}.{cls.__qualname__}",
        "strength": "class_only; exact provider implementation/configuration is not introspected",
    }
    if isinstance(provider, JsonCLIProvider):
        try:
            executable_path = Path(provider.executable)
            if (
                not executable_path.is_file()
                or executable_path.stat().st_size > _MAX_PROVIDER_IDENTITY_BYTES
            ):
                raise ProposalWorkflowError(
                    "configured provider artifact exceeds identity hashing budget"
                )
            digest = hashlib.sha256()
            size = 0
            with executable_path.open("rb") as executable:
                for chunk in iter(lambda: executable.read(1024 * 1024), b""):
                    size += len(chunk)
                    if size > _MAX_PROVIDER_IDENTITY_BYTES:
                        raise ProposalWorkflowError(
                            "configured provider artifact exceeds identity hashing budget"
                        )
                    digest.update(chunk)
        except OSError as exc:
            raise ProposalWorkflowError(
                "cannot establish configured provider identity"
            ) from exc
        identity.update(
            {
                "strength": "executable_sha256_and_size; path intentionally omitted",
                "executable_sha256": digest.hexdigest(),
                "executable_size_bytes": size,
            }
        )
    return identity


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _receipt_path(ledger_path: str | Path) -> Path:
    return Path(f"{ledger_path}.proposal.json")


def _receipt_digest(receipt: dict) -> str:
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    return hashlib.sha256(_canonical_json(unsigned)).hexdigest()


def _atomic_write(path: Path, data: bytes, *, exclusive: bool) -> None:
    """Durably replace a small receipt, or create it without clobbering a race."""
    if len(data) > _MAX_RECEIPT_BYTES:
        raise ProposalWorkflowError("proposal receipt exceeds its size budget")
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if exclusive:
            os.link(temp, path)
            temp.unlink()
        else:
            os.replace(temp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except FileExistsError as exc:
        raise ProposalWorkflowError(
            "proposal receipt appeared concurrently; refusing provider retry"
        ) from exc
    except OSError as exc:
        raise ProposalWorkflowError("could not durably write proposal receipt") from exc
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _load_receipt(path: Path) -> dict | None:
    if not os.path.lexists(path):
        return None
    try:
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size > _MAX_RECEIPT_BYTES
        ):
            raise ValueError("not a bounded regular file")
        raw = path.read_bytes()

        def reject_duplicate_keys(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("duplicate receipt key")
                value[key] = item
            return value

        receipt = json.loads(
            raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys
        )
        if (
            not isinstance(receipt, dict)
            or _canonical_json(receipt) != raw
            or receipt.get("receipt_sha256") != _receipt_digest(receipt)
        ):
            raise ValueError("receipt digest mismatch or non-canonical encoding")
        return receipt
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ) as exc:
        raise ProposalWorkflowError(
            "existing proposal receipt is unreadable or corrupt; refusing to retry"
        ) from exc


def _receipt_base(
    *,
    protocol_hash: str,
    summary: DevelopmentSummary,
    provider_identity: dict,
    limits: ProposalLimits,
    baseline_candidate_count: int,
    candidate_evaluation_budget: int,
) -> dict:
    return {
        "receipt_version": _RECEIPT_VERSION,
        "workflow_protocol_sha256": protocol_hash,
        "development_summary": {
            "bars_tested": summary.bars_tested,
            "trade_count": summary.trade_count,
            "final_equity": summary.final_equity,
            "max_drawdown": summary.max_drawdown,
            "max_drawdown_fraction": summary.max_drawdown_fraction,
        },
        "summary_semantics": SUMMARY_SEMANTICS,
        "provider_identity": provider_identity,
        "proposal_budget": {
            "max_proposals": limits.max_proposals,
            "timeout_seconds": float(limits.timeout_seconds),
            "max_stdout_bytes": limits.max_stdout_bytes,
        },
        "candidate_evaluation_budget": {
            "whole_workflow_max_candidates": candidate_evaluation_budget,
            "baseline_candidates": baseline_candidate_count,
            "remaining_candidates_for_final_search": candidate_evaluation_budget
            - baseline_candidate_count,
        },
    }


def _receipt_proposals(
    path: Path, base: dict
) -> tuple[dict[str, int | bool], ...] | None:
    receipt = _load_receipt(path)
    if receipt is None:
        return None
    for key, value in base.items():
        if receipt.get(key) != value:
            raise ProposalWorkflowError(
                f"existing proposal receipt {key} differs; refusing resume"
            )
    if receipt.get("status") != "complete":
        raise ProposalWorkflowError(
            "proposal receipt is incomplete; refusing provider retry"
        )
    proposals = receipt.get("proposals")
    if not isinstance(proposals, list) or not proposals:
        raise ProposalWorkflowError(
            "proposal receipt has no complete result; refusing resume"
        )
    result_digest = hashlib.sha256(_canonical_json(proposals)).hexdigest()
    if receipt.get("proposal_result_sha256") != result_digest:
        raise ProposalWorkflowError("proposal result digest mismatch; refusing resume")
    cleaned = []
    for item in proposals:
        if (
            not isinstance(item, dict)
            or set(item) != {"fast_period", "slow_period", "allow_short"}
            or type(item["fast_period"]) is not int
            or type(item["slow_period"]) is not int
            or type(item["allow_short"]) is not bool
        ):
            raise ProposalWorkflowError(
                "proposal receipt result has invalid shape; refusing resume"
            )
        cleaned.append(dict(item))
    return tuple(cleaned)


def _write_started_receipt(path: Path, base: dict) -> dict:
    receipt = {**base, "status": "started"}
    receipt["receipt_sha256"] = _receipt_digest(receipt)
    _atomic_write(path, _canonical_json(receipt), exclusive=True)
    return receipt


def _complete_receipt(
    path: Path, started: dict, proposals: tuple[dict[str, int | bool], ...]
) -> str:
    current = _load_receipt(path)
    if current != started:
        raise ProposalWorkflowError(
            "proposal receipt changed during provider call; refusing overwrite"
        )
    proposal_list = [dict(item) for item in proposals]
    receipt = {
        **{
            key: value
            for key, value in started.items()
            if key not in {"status", "receipt_sha256"}
        },
        "status": "complete",
        "proposals": proposal_list,
        "proposal_result_sha256": hashlib.sha256(
            _canonical_json(proposal_list)
        ).hexdigest(),
    }
    receipt["receipt_sha256"] = _receipt_digest(receipt)
    _atomic_write(path, _canonical_json(receipt), exclusive=False)
    return receipt["receipt_sha256"]


class _LabeledProvider:
    """Augment the JSON request with explicit aggregate metric semantics."""

    def __init__(self, provider: JSONProposalProvider):
        self.provider = provider

    def generate(
        self, request_json: bytes, *, timeout_seconds: float, max_stdout_bytes: int
    ) -> bytes:
        request = json.loads(request_json.decode("utf-8"))
        request["metric_semantics"] = SUMMARY_SEMANTICS
        request["task"] += (
            " Summary metrics are aggregate training-window evaluations across baseline candidates, "
            "not unique bars or one combined equity path; follow metric_semantics exactly."
        )
        return self.provider.generate(
            _canonical_json(request),
            timeout_seconds=timeout_seconds,
            max_stdout_bytes=max_stdout_bytes,
        )


def _grid_candidate_count(space: controller_api.SearchSpace) -> int:
    return sum(
        fast < slow for fast in space.fast_periods for slow in space.slow_periods
    ) * len(space.allow_short_values)


def _expanded_space(
    base: controller_api.SearchSpace,
    proposals: tuple[dict[str, int | bool], ...],
    candidate_budget: int,
) -> controller_api.SearchSpace:
    fast_values = set(base.fast_periods)
    slow_values = set(base.slow_periods)
    short_values = set(base.allow_short_values)
    for proposal in proposals:
        fast_values.add(proposal["fast_period"])
        slow_values.add(proposal["slow_period"])
        short_values.add(proposal["allow_short"])
    try:
        return controller_api.SearchSpace(
            fast_periods=tuple(sorted(fast_values)),
            slow_periods=tuple(sorted(slow_values)),
            allow_short_values=tuple(sorted(short_values)),
            max_candidates=candidate_budget,
        )
    except (TypeError, ValueError) as exc:
        raise ProposalWorkflowError(
            "proposal expansion exceeds or violates the declared controller candidate budget"
        ) from exc


def run_proposal_workflow(
    bars: Sequence[engine.Bar],
    ledger_path: str | Path,
    *,
    provider: JSONProposalProvider | None = None,
    allow_trusted_external_process: bool = False,
    limits: ProposalLimits = ProposalLimits(),
    search_space: controller_api.SearchSpace = controller_api.SearchSpace(),
    constraints: controller_api.Constraints = controller_api.Constraints(),
    backtest_config: engine.BacktestConfig = engine.BacktestConfig(),
    train_fraction: float = 0.6,
    validation_fraction: float = 0.2,
    windows_per_split: int = 2,
    stress_cases=controller_api.DEFAULT_STRESS_CASES,
) -> ProposalWorkflowResult:
    """Run bounded proposals plus the controller's DEVELOPMENT search only.

    ``provider=None`` selects the deterministic built-in fallback. Any supplied
    provider requires an explicit ``allow_trusted_external_process=True`` opt-in.
    That provider may be an external process and is not OS sandboxed; the user
    must trust it. The workflow supplies only numeric development summaries,
    never raw bars, timestamps, validation/holdout results, or holdout data.

    The temporary baseline run produces the sanitized development summary. The
    final durable controller expands finite parameter axes to include suggestions;
    its SearchSpace enforces the hard total-candidate cap. No holdout evaluation
    is attempted. Provider failures, invalid proposals, and over-budget grids
    fail closed without running the final search.
    """
    if type(allow_trusted_external_process) is not bool:
        raise TypeError("allow_trusted_external_process must be bool")
    if provider is not None and not allow_trusted_external_process:
        raise PermissionError(
            "explicit opt-in required: set allow_trusted_external_process=True; provider processes are trusted and not OS sandboxed"
        )
    if not isinstance(limits, ProposalLimits):
        raise TypeError("limits must be ProposalLimits")
    if not isinstance(search_space, controller_api.SearchSpace):
        raise TypeError("search_space must be SearchSpace")
    if not isinstance(ledger_path, (str, Path)):
        raise TypeError("ledger_path must be a path")

    baseline_candidate_count = _grid_candidate_count(search_space)
    if baseline_candidate_count < 1:
        raise ProposalWorkflowError("base search space has no feasible candidate")
    if baseline_candidate_count > search_space.max_candidates:
        raise ProposalWorkflowError("base search exceeds candidate budget")
    # The caller's max_candidates is a whole-workflow cap, not a per-stage cap:
    # baseline trials + final trials may not exceed it.
    remaining_candidate_budget = search_space.max_candidates - baseline_candidate_count
    if remaining_candidate_budget < baseline_candidate_count:
        raise ProposalWorkflowError(
            "candidate budget cannot cover both baseline and final development searches"
        )

    # Proposal count is capped independently from the remaining finite
    # controller trial budget; stdout and runtime remain bounded by limits.
    capped_limits = ProposalLimits(
        max_proposals=min(limits.max_proposals, remaining_candidate_budget),
        min_fast_period=limits.min_fast_period,
        max_fast_period=limits.max_fast_period,
        min_slow_period=limits.min_slow_period,
        max_slow_period=limits.max_slow_period,
        timeout_seconds=limits.timeout_seconds,
        max_stdout_bytes=limits.max_stdout_bytes,
    )

    kwargs = _controller_kwargs(
        search_space=search_space,
        constraints=constraints,
        backtest_config=backtest_config,
        train_fraction=train_fraction,
        validation_fraction=validation_fraction,
        windows_per_split=windows_per_split,
        stress_cases=stress_cases,
    )
    # The scratch ledger is isolated and deleted on exit; the user's durable
    # ledger is created only after proposals have passed all bounds checks.
    with tempfile.TemporaryDirectory(prefix="fx-proposal-baseline-") as scratch:
        baseline = controller_api.ResearchController(
            bars, Path(scratch) / "baseline.sqlite3", **kwargs
        )
        baseline_result = baseline.run_search()
    summary = _summary_from_development(baseline_result)

    receipt_path = _receipt_path(ledger_path)
    provider_identity = _provider_identity(provider)
    receipt_base = _receipt_base(
        protocol_hash=baseline.protocol_hash,
        summary=summary,
        provider_identity=provider_identity,
        limits=capped_limits,
        baseline_candidate_count=baseline_candidate_count,
        candidate_evaluation_budget=search_space.max_candidates,
    )
    proposals = _receipt_proposals(receipt_path, receipt_base)
    if proposals is None:
        # Claim the ledger receipt before invoking any provider. A crash or
        # provider failure leaves a durable incomplete receipt, so a restart
        # fails closed instead of silently asking for a different result.
        started_receipt = _write_started_receipt(receipt_path, receipt_base)
        if provider is None:
            fallback_seed = next(
                (
                    {"fast_period": fast, "slow_period": slow, "allow_short": short}
                    for fast in search_space.fast_periods
                    if capped_limits.min_fast_period
                    <= fast
                    <= capped_limits.max_fast_period
                    for slow in search_space.slow_periods
                    if capped_limits.min_slow_period
                    <= slow
                    <= capped_limits.max_slow_period
                    and fast < slow
                    for short in search_space.allow_short_values
                ),
                None,
            )
            if fallback_seed is None:
                raise ProposalWorkflowError(
                    "no base-grid parameter fits the fallback proposal bounds"
                )
            active_provider = DeterministicFallbackProvider(
                search_space.allow_short_values, fallback_seed
            )
        else:
            active_provider = provider
        try:
            proposals = propose_strategies(
                summary, _LabeledProvider(active_provider), capped_limits
            )
        except Exception as exc:
            if isinstance(exc, ProposalError):
                raise
            raise ProposalWorkflowError(
                "proposal provider failed; incomplete receipt prevents retry"
            ) from exc
        if len(proposals) > capped_limits.max_proposals:
            raise ProposalWorkflowError("provider exceeded the proposal count budget")
        receipt_sha256 = _complete_receipt(receipt_path, started_receipt, proposals)
    else:
        saved_receipt = _load_receipt(receipt_path)
        receipt_sha256 = saved_receipt["receipt_sha256"]

    # ai_proposals enforces numeric bounds; this additional step intersects them
    # with the caller's finite boolean/search protocol before any durable run.
    for item in proposals:
        if (
            item["fast_period"]
            not in range(
                capped_limits.min_fast_period, capped_limits.max_fast_period + 1
            )
            or item["slow_period"]
            not in range(
                capped_limits.min_slow_period, capped_limits.max_slow_period + 1
            )
            or item["fast_period"] >= item["slow_period"]
            or item["allow_short"] not in search_space.allow_short_values
        ):
            raise ProposalWorkflowError(
                "proposal falls outside the finite search protocol (including allow_short values)"
            )

    final_space = _expanded_space(search_space, proposals, remaining_candidate_budget)
    proposals_json = json.dumps(
        [{"family": "sma_crossover", **item} for item in proposals],
        allow_nan=False,
        separators=(",", ":"),
    )
    try:
        controller = controller_api.ResearchController(
            bars,
            ledger_path,
            proposals_json=proposals_json,
            **_controller_kwargs(
                search_space=final_space,
                constraints=constraints,
                backtest_config=backtest_config,
                train_fraction=train_fraction,
                validation_fraction=validation_fraction,
                windows_per_split=windows_per_split,
                stress_cases=stress_cases,
            ),
        )
    except (TypeError, ValueError) as exc:
        raise ProposalWorkflowError(
            "final controller rejected bounded proposal configuration"
        ) from exc
    search_report = controller.run_search()
    return ProposalWorkflowResult(
        controller=controller,
        development_summary=summary,
        proposals=proposals,
        proposal_source="external_provider"
        if provider is not None
        else "deterministic_fallback",
        provider_notice=EXTERNAL_PROCESS_NOTICE
        if provider is not None
        else FALLBACK_NOTICE,
        search_space=final_space,
        baseline_candidate_count=baseline_candidate_count,
        final_candidate_count=search_report["candidate_count"],
        candidate_evaluation_budget=search_space.max_candidates,
        total_candidate_evaluations=baseline_candidate_count
        + search_report["candidate_count"],
        search_report=search_report,
        summary_semantics=dict(SUMMARY_SEMANTICS),
        proposal_receipt_path=str(receipt_path),
        proposal_receipt_sha256=receipt_sha256,
        holdout_evaluated=False,
    )
