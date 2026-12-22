"""Offline, restart-safe controller for bounded FX research.

Public API: ResearchController(bars, ledger_path, ...) accepts already-loaded
research_engine.Bar objects and a SQLite ledger path. run_search() evaluates a
finite strategy set on chronological training and validation windows, committing
each trial atomically. freeze_best() freezes the development-only winner and
runs predeclared development cost stresses. evaluate_final_holdout() durably
consumes the final holdout at most once per intact SQLite ledger file, across
restarts; this is not a cross-copy or cryptographic tamper-resistance guarantee.
Validation is selection data, not independent confirmation. Each segment receives
at most its strategy's slow-period number of strictly preceding bars (the exact
SMA lookback needed to preserve the previous-bar signal at the next open); each
simulated segment starts flat. Window count and strategy lookback are bounded.

Optional AI integration is data-only: proposals_json is a JSON list of
{family, fast_period, slow_period, allow_short} objects, restricted to the
finite SearchSpace. No executable code, AI service, broker, network, or order
integration exists. CLI accepts bars as JSON on stdin, optional
--proposals-json, and requires --evaluate-holdout to spend the holdout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import statistics
import sys
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence

import research_engine as engine

MAX_WINDOWS_PER_SPLIT = 32
MAX_LOOKBACK_BARS = 10_000


class LedgerMismatchError(RuntimeError):
    """Existing ledger belongs to another dataset or research protocol."""


class HoldoutAlreadyUsedError(RuntimeError):
    """The durable ledger records that the one-time holdout was consumed."""


class NoFeasibleStrategyError(RuntimeError):
    """No candidate met the constraints fixed before search began."""


@dataclass(frozen=True)
class SearchSpace:
    fast_periods: tuple[int, ...] = (3, 5, 8)
    slow_periods: tuple[int, ...] = (10, 20, 30)
    allow_short_values: tuple[bool, ...] = (False, True)
    max_candidates: int = 100

    def __post_init__(self):
        if (
            not self.fast_periods
            or not self.slow_periods
            or not self.allow_short_values
        ):
            raise ValueError("search-space parameter lists must be non-empty")
        for name, vals in (
            ("fast_periods", self.fast_periods),
            ("slow_periods", self.slow_periods),
        ):
            if any(
                isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in vals
            ):
                raise ValueError(f"{name} must contain positive integers")
            if any(v > MAX_LOOKBACK_BARS for v in vals):
                raise ValueError(f"{name} values must not exceed {MAX_LOOKBACK_BARS}")
            if len(set(vals)) != len(vals):
                raise ValueError(f"{name} values must be unique")
        if any(type(v) is not bool for v in self.allow_short_values) or len(
            set(self.allow_short_values)
        ) != len(self.allow_short_values):
            raise ValueError("allow_short_values must contain unique booleans")
        if (
            isinstance(self.max_candidates, bool)
            or not isinstance(self.max_candidates, int)
            or self.max_candidates < 1
        ):
            raise ValueError("max_candidates must be a positive integer")
        if (
            len(self.fast_periods)
            * len(self.slow_periods)
            * len(self.allow_short_values)
            > self.max_candidates
        ):
            raise ValueError("declared grid exceeds max_candidates")
        if any(not any(f < s for s in self.slow_periods) for f in self.fast_periods):
            raise ValueError("each fast period must be below at least one slow period")


@dataclass(frozen=True)
class Constraints:
    min_total_trades: int = 1
    max_drawdown_fraction: float = 0.25
    min_profitable_windows: int = 0

    def __post_init__(self):
        for name in ("min_total_trades", "min_profitable_windows"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if (
            not math.isfinite(self.max_drawdown_fraction)
            or not 0 <= self.max_drawdown_fraction <= 1
        ):
            raise ValueError("max_drawdown_fraction must be finite and in [0, 1]")


@dataclass(frozen=True)
class StressCase:
    name: str
    spread_multiplier: float
    slippage_multiplier: float


DEFAULT_STRESS_CASES = (
    StressCase("spread_1_5x_slippage_2x", 1.5, 2.0),
    StressCase("spread_2x_slippage_2x", 2.0, 2.0),
)


def _json_default(v):
    if isinstance(v, datetime):
        return v.isoformat()
    if hasattr(v, "__dataclass_fields__"):
        return asdict(v)
    if isinstance(v, tuple):
        return list(v)
    raise TypeError(f"cannot serialize {type(v).__name__}")


def _canonical(v):
    return json.dumps(
        v, sort_keys=True, separators=(",", ":"), allow_nan=False, default=_json_default
    )


def _digest(v):
    return hashlib.sha256(_canonical(v).encode("utf-8")).hexdigest()


def _bar_payload(b):
    return {
        "timestamp": b.timestamp.isoformat(),
        "open": b.open,
        "high": b.high,
        "low": b.low,
        "close": b.close,
        "spread": b.spread,
    }


def _trade_payload(t):
    return {
        "side": t.side,
        "entry_time": t.entry_time.isoformat(),
        "exit_time": t.exit_time.isoformat(),
        "entry_price": t.entry_price,
        "exit_price": t.exit_price,
        "quantity": t.quantity,
        "gross_pnl": t.gross_pnl,
        "entry_commission": t.entry_commission,
        "exit_commission": t.exit_commission,
        "net_pnl": t.net_pnl,
        "exit_reason": t.exit_reason,
    }


def parse_proposals(proposals_json, space: SearchSpace):
    """Strictly parse bounded parameter proposals; never evaluate code."""
    if proposals_json is None:
        return ()
    raw = (
        json.loads(proposals_json)
        if isinstance(proposals_json, str)
        else proposals_json
    )
    if isinstance(raw, dict):
        if set(raw) != {"proposals"}:
            raise ValueError("proposal object must contain only 'proposals'")
        raw = raw["proposals"]
    if not isinstance(raw, list):
        raise ValueError("proposals must be a JSON array")
    if len(raw) > space.max_candidates:
        raise ValueError("proposal count exceeds max_candidates")
    accepted = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict) or set(item) != {
            "family",
            "fast_period",
            "slow_period",
            "allow_short",
        }:
            raise ValueError(
                f"proposal {i} must contain exactly family, fast_period, slow_period, allow_short"
            )
        if item["family"] != "sma_crossover":
            raise ValueError(f"proposal {i}: unsupported family")
        f, s, short = item["fast_period"], item["slow_period"], item["allow_short"]
        if isinstance(f, bool) or not isinstance(f, int) or f not in space.fast_periods:
            raise ValueError(f"proposal {i}: fast_period outside finite search space")
        if isinstance(s, bool) or not isinstance(s, int) or s not in space.slow_periods:
            raise ValueError(f"proposal {i}: slow_period outside finite search space")
        if type(short) is not bool or short not in space.allow_short_values:
            raise ValueError(f"proposal {i}: allow_short outside finite search space")
        if f >= s:
            raise ValueError(f"proposal {i}: require fast_period < slow_period")
        accepted.append(engine.StrategyConfig(f, s, short))
    return tuple(accepted)


class ResearchController:
    """Bounded offline search with a durable, one-use final holdout."""

    LEDGER_VERSION = "5"

    def __init__(
        self,
        bars: Sequence[engine.Bar],
        ledger_path,
        *,
        backtest_config=engine.BacktestConfig(),
        search_space=SearchSpace(),
        constraints=Constraints(),
        train_fraction=0.6,
        validation_fraction=0.2,
        windows_per_split=2,
        proposals_json=None,
        stress_cases=DEFAULT_STRESS_CASES,
    ):
        self.bars = engine.validate_bars(bars)
        if (
            isinstance(windows_per_split, bool)
            or not isinstance(windows_per_split, int)
            or not 2 <= windows_per_split <= MAX_WINDOWS_PER_SPLIT
        ):
            raise ValueError(
                f"windows_per_split must be an integer in [2, {MAX_WINDOWS_PER_SPLIT}]"
            )
        self.splits = engine.chronological_split(
            self.bars,
            train_fraction=train_fraction,
            validation_fraction=validation_fraction,
        )
        self.search_space, self.constraints, self.backtest_config = (
            search_space,
            constraints,
            backtest_config,
        )
        self.windows_per_split = windows_per_split
        self.proposals = parse_proposals(proposals_json, search_space)
        self.candidates = self._make_candidates()
        if not self.candidates:
            raise ValueError("search candidate set is empty")
        if len(self.candidates) > search_space.max_candidates:
            raise ValueError("combined grid and proposals exceed max_candidates")
        if not stress_cases or any(
            not c.name
            or not math.isfinite(c.spread_multiplier)
            or c.spread_multiplier < 1
            or not math.isfinite(c.slippage_multiplier)
            or c.slippage_multiplier < 1
            for c in stress_cases
        ):
            raise ValueError(
                "stress cases must be named and use finite multipliers >= 1"
            )
        if len({c.name for c in stress_cases}) != len(stress_cases):
            raise ValueError("stress case names must be unique")
        self.stress_cases = tuple(stress_cases)
        self.windows = self._make_windows()
        self.ledger_path = str(ledger_path)
        self.dataset_hash = _digest([_bar_payload(b) for b in self.bars])
        try:
            self.engine_hash = hashlib.sha256(
                Path(engine.__file__).read_bytes()
            ).hexdigest()
            self.controller_hash = hashlib.sha256(
                Path(__file__).read_bytes()
            ).hexdigest()
        except (OSError, TypeError) as exc:
            raise RuntimeError("cannot establish local code provenance") from exc
        self.protocol = {
            "ledger_version": self.LEDGER_VERSION,
            "engine_sha256": self.engine_hash,
            "controller_sha256": self.controller_hash,
            "backtest_config": asdict(backtest_config),
            "search_space": asdict(search_space),
            "constraints": asdict(constraints),
            "train_fraction": train_fraction,
            "validation_fraction": validation_fraction,
            "windows_per_split": windows_per_split,
            "windows": [
                {
                    "name": n,
                    "start": w[0].timestamp.isoformat(),
                    "end": w[-1].timestamp.isoformat(),
                    "bars": len(w),
                    "available_prior_bars": len(self.window_priors[n]),
                    "max_strategy_warmup_bars": len(self.window_priors[n]),
                    "role": "selection_data"
                    if n.startswith("validation_")
                    else "training_data",
                }
                for n, w in self.windows
            ],
            "warmup_protocol": (
                f"each strategy receives at most its slow_period ({MAX_LOOKBACK_BARS} maximum) most recent strictly preceding bars; "
                "this preserves the SMA signal available at the first scored bar's open; no holdout bars enter development; "
                "holdout receives the same bounded preceding lookback; each scored segment starts flat"
            ),
            "max_lookback_bars": MAX_LOOKBACK_BARS,
            "max_windows_per_split": MAX_WINDOWS_PER_SPLIT,
            "candidates": [asdict(c) for c in self.candidates],
            "stress_cases": [asdict(c) for c in self.stress_cases],
        }
        self.protocol_hash = _digest(self.protocol)
        self._initialize_ledger()

    def _make_candidates(self):
        cs = {
            engine.StrategyConfig(f, s, short)
            for f in self.search_space.fast_periods
            for s in self.search_space.slow_periods
            if f < s
            for short in self.search_space.allow_short_values
        }
        cs.update(self.proposals)
        return tuple(
            sorted(cs, key=lambda c: (c.fast_period, c.slow_period, c.allow_short))
        )

    def _make_windows(self):
        out = []
        self.window_priors = {}
        max_lookback = max(c.slow_period for c in self.candidates)
        for label, segment in (
            ("train", self.splits.train),
            ("validation", self.splits.validation),
        ):
            if len(segment) < self.windows_per_split:
                raise ValueError(
                    f"{label} split too short for {self.windows_per_split} separate windows"
                )
            for i in range(self.windows_per_split):
                a = len(segment) * i // self.windows_per_split
                b = len(segment) * (i + 1) // self.windows_per_split
                window = tuple(segment[a:b])
                if not window:
                    raise ValueError("development window cannot be empty")
                name = f"{label}_{i + 1}"
                ranges = (
                    ((self.splits.train, len(self.splits.train)), (segment, a))
                    if label == "validation"
                    else ((segment, a),)
                )
                prior = self._last_bars(ranges, max_lookback)
                self.window_priors[name] = prior
                out.append((name, window))
        return tuple(out)

    @staticmethod
    def _last_bars(ranges, count):
        """Return a bounded chronological suffix of (sequence, exclusive_end) ranges."""
        if count <= 0:
            return ()
        chunks = []
        remaining = count
        for sequence, end in reversed(ranges):
            start = max(0, end - remaining)
            chunk = sequence[start:end]
            if chunk:
                chunks.append(chunk)
                remaining -= len(chunk)
            if not remaining:
                break
        return tuple(bar for chunk in reversed(chunks) for bar in chunk)

    def _window_prior(self, strategy, name):
        return self.window_priors[name][-strategy.slow_period :]

    def _holdout_prior(self, strategy):
        return self._last_bars(
            (
                (self.splits.train, len(self.splits.train)),
                (self.splits.validation, len(self.splits.validation)),
            ),
            strategy.slow_period,
        )

    def _connect(self):
        c = sqlite3.connect(self.ledger_path, timeout=30, isolation_level=None)
        try:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            return c
        except BaseException:
            c.close()
            raise

    def _initialize_ledger(self):
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS trials (candidate_id TEXT PRIMARY KEY, strategy_json TEXT NOT NULL, result_json TEXT NOT NULL, result_sha256 TEXT NOT NULL, feasible INTEGER NOT NULL CHECK(feasible IN (0,1)), score REAL NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS frozen (id INTEGER PRIMARY KEY CHECK(id=1), candidate_id TEXT NOT NULL, strategy_json TEXT NOT NULL, development_score REAL NOT NULL, stress_json TEXT NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS holdout (id INTEGER PRIMARY KEY CHECK(id=1), strategy_json TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('attempted','completed')), result_json TEXT, result_sha256 TEXT, CHECK((status='attempted' AND result_json IS NULL AND result_sha256 IS NULL) OR (status='completed' AND result_json IS NOT NULL AND result_sha256 IS NOT NULL)))"
            )
            old = dict(c.execute("SELECT key,value FROM metadata"))
            expected = {
                "ledger_version": self.LEDGER_VERSION,
                "dataset_sha256": self.dataset_hash,
                "protocol_sha256": self.protocol_hash,
                "engine_sha256": self.engine_hash,
            }
            if not old:
                c.executemany(
                    "INSERT INTO metadata(key,value) VALUES(?,?)", expected.items()
                )
            elif old != expected:
                c.rollback()
                raise LedgerMismatchError(
                    "ledger dataset/protocol/engine hash differs; refusing resume or holdout reuse"
                )
            c.commit()
        except BaseException:
            try:
                c.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            c.close()

    def _candidate_id(self, strategy):
        return _digest(asdict(strategy))

    def _evaluate_windows(
        self, strategy, config=None, spread_multiplier=1.0, slippage_multiplier=1.0
    ):
        base = config or self.backtest_config
        fixed = (
            base.fixed_spread * spread_multiplier
            if base.fixed_spread is not None
            else None
        )
        cfg = engine.BacktestConfig(
            initial_equity=base.initial_equity,
            quantity=base.quantity,
            fixed_spread=fixed,
            slippage=base.slippage * slippage_multiplier,
            commission_per_unit=base.commission_per_unit,
            stop_loss=base.stop_loss,
            take_profit=base.take_profit,
        )
        out = []
        for name, bars in self.windows:
            bs = self._costed_bars(bars, spread_multiplier)
            prior = self._costed_bars(
                self._window_prior(strategy, name), spread_multiplier
            )
            r = engine.run_backtest(bs, strategy, cfg, prior_bars=prior)
            out.append(
                {
                    "window": name,
                    "bars": r.bars_tested,
                    "start": bs[0].timestamp.isoformat(),
                    "end": bs[-1].timestamp.isoformat(),
                    "role": "selection_data"
                    if name.startswith("validation_")
                    else "training_data",
                    "warmup_bars": len(prior),
                    "trades": len(r.trades),
                    "net_pnl": r.final_equity - cfg.initial_equity,
                    "return_fraction": (r.final_equity - cfg.initial_equity)
                    / cfg.initial_equity,
                    "final_equity": r.final_equity,
                    "max_drawdown": r.max_drawdown,
                    "max_drawdown_fraction": r.max_drawdown_fraction,
                    "trade_details": [_trade_payload(t) for t in r.trades],
                }
            )
        return out

    @staticmethod
    def _costed_bars(bars, spread_multiplier):
        return tuple(
            engine.Bar(
                b.timestamp,
                b.open,
                b.high,
                b.low,
                b.close,
                b.spread * spread_multiplier if b.spread is not None else None,
            )
            for b in bars
        )

    def _trial(self, strategy):
        cid = self._candidate_id(strategy)
        with closing(self._connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM frozen WHERE id=1").fetchone():
                c.rollback()
                raise RuntimeError("search is frozen; no further trials allowed")
            saved = c.execute(
                "SELECT candidate_id,strategy_json,result_json,result_sha256,feasible,score FROM trials WHERE candidate_id=?",
                (cid,),
            ).fetchone()
            if saved:
                result = self._validate_trial_row(saved)
                c.commit()
                return result
            windows = self._evaluate_windows(strategy)
            trades = sum(w["trades"] for w in windows)
            worst_dd = max(w["max_drawdown_fraction"] for w in windows)
            profitable = sum(w["net_pnl"] > 0 for w in windows)
            returns = [w["return_fraction"] for w in windows]
            mean = statistics.fmean(returns)
            median = statistics.median(returns)
            feasible = (
                trades >= self.constraints.min_total_trades
                and worst_dd <= self.constraints.max_drawdown_fraction
                and profitable >= self.constraints.min_profitable_windows
            )
            result = {
                "strategy": asdict(strategy),
                "windows": windows,
                "total_trades": trades,
                "worst_window_drawdown_fraction": worst_dd,
                "profitable_windows": profitable,
                "mean_window_return_fraction": mean,
                "median_window_return_fraction": median,
                "feasible": feasible,
                "rank_score": median,
            }
            result_json = _canonical(result)
            c.execute(
                "INSERT INTO trials VALUES(?,?,?,?,?,?)",
                (
                    cid,
                    _canonical(asdict(strategy)),
                    result_json,
                    hashlib.sha256(result_json.encode()).hexdigest(),
                    int(feasible),
                    median,
                ),
            )
            c.commit()
            return result

    def run_search(self):
        """Evaluate missing candidates; return the persisted development results."""
        results = []
        with closing(self._connect()) as c:
            if c.execute("SELECT 1 FROM frozen WHERE id=1").fetchone():
                raise RuntimeError("search is frozen; no further trials allowed")
        for candidate in self.candidates:
            results.append(self._trial(candidate))
        return {
            "dataset_sha256": self.dataset_hash,
            "protocol_sha256": self.protocol_hash,
            "candidate_count": len(self.candidates),
            "results": results,
        }

    def _validate_trial_row(self, row):
        """Check ledger columns against independently derived trial facts."""
        try:
            cid, strategy_json, result_json, result_hash, feasible_col, score_col = row
            expected_by_id = {self._candidate_id(x): x for x in self.candidates}
            strategy = expected_by_id.get(cid)
            if strategy is None:
                raise ValueError("unknown candidate id")
            if strategy_json != _canonical(asdict(strategy)):
                raise ValueError("strategy column differs from candidate id")
            if hashlib.sha256(result_json.encode("utf-8")).hexdigest() != result_hash:
                raise ValueError("result hash mismatch")
            result = json.loads(result_json)
            required = {
                "strategy",
                "windows",
                "total_trades",
                "worst_window_drawdown_fraction",
                "profitable_windows",
                "mean_window_return_fraction",
                "median_window_return_fraction",
                "feasible",
                "rank_score",
            }
            if not isinstance(result, dict) or set(result) != required:
                raise ValueError("invalid result shape")
            if result["strategy"] != asdict(strategy):
                raise ValueError("result strategy differs from candidate")
            windows = result["windows"]
            if not isinstance(windows, list) or [
                w.get("window") if isinstance(w, dict) else None for w in windows
            ] != [name for name, _ in self.windows]:
                raise ValueError("result windows differ from protocol")
            returns = []
            trades = 0
            worst_dd = 0.0
            profitable = 0
            for w, (name, window) in zip(windows, self.windows):
                if not isinstance(w, dict):
                    raise ValueError("invalid window report")
                expected_role = (
                    "selection_data"
                    if name.startswith("validation_")
                    else "training_data"
                )
                if w.get("role") != expected_role:
                    raise ValueError("window role differs from protocol")
                if w.get("warmup_bars") != min(
                    len(self.window_priors[name]), strategy.slow_period
                ):
                    raise ValueError("window warmup count differs from protocol")
                for key in (
                    "trades",
                    "net_pnl",
                    "return_fraction",
                    "final_equity",
                    "max_drawdown",
                    "max_drawdown_fraction",
                ):
                    v = w.get(key)
                    if (
                        isinstance(v, bool)
                        or not isinstance(v, (int, float))
                        or not math.isfinite(v)
                    ):
                        raise ValueError("invalid window metric")
                if not isinstance(w["trades"], int) or w["trades"] < 0:
                    raise ValueError("invalid trade count")
                # P&L/equity are currency; return_fraction is dimensionless and
                # must use the configured initial equity as its denominator.
                if not math.isclose(
                    w["final_equity"] - self.backtest_config.initial_equity,
                    w["net_pnl"],
                    rel_tol=1e-12,
                    abs_tol=1e-9,
                ):
                    raise ValueError("window final equity and net P&L disagree")
                if not math.isclose(
                    w["net_pnl"] / self.backtest_config.initial_equity,
                    w["return_fraction"],
                    rel_tol=1e-12,
                    abs_tol=1e-12,
                ):
                    raise ValueError(
                        "window return fraction disagrees with configured initial equity"
                    )
                trades += w["trades"]
                returns.append(w["return_fraction"])
                worst_dd = max(worst_dd, w["max_drawdown_fraction"])
                profitable += w["net_pnl"] > 0
            # Re-simulate each segment with committed data, config, strategy and
            # strictly-prior warmup. This also validates trade details, drawdown,
            # window metadata, and metrics if an editor recomputed the row hash.
            expected_windows = self._evaluate_windows(strategy)
            if len(windows) != len(expected_windows) or any(
                _canonical(actual) != _canonical(expected)
                for actual, expected in zip(windows, expected_windows)
            ):
                raise ValueError(
                    "persisted window report disagrees with configured backtest"
                )
            mean = statistics.fmean(returns)
            median = statistics.median(returns)
            feasible = (
                trades >= self.constraints.min_total_trades
                and worst_dd <= self.constraints.max_drawdown_fraction
                and profitable >= self.constraints.min_profitable_windows
            )
            if (
                result["total_trades"] != trades
                or result["worst_window_drawdown_fraction"] != worst_dd
                or result["profitable_windows"] != profitable
                or result["mean_window_return_fraction"] != mean
                or result["median_window_return_fraction"] != median
                or result["rank_score"] != median
                or result["feasible"] is not feasible
            ):
                raise ValueError(
                    "result aggregates disagree with windows or constraints"
                )
            if (
                type(feasible_col) is not int
                or feasible_col not in (0, 1)
                or bool(feasible_col) != feasible
            ):
                raise ValueError("feasible column disagrees with result")
            if (
                isinstance(score_col, bool)
                or not isinstance(score_col, (int, float))
                or not math.isfinite(score_col)
                or score_col != median
            ):
                raise ValueError("score column disagrees with derived rank score")
            _canonical(result)
            return result
        except LedgerMismatchError:
            raise
        except Exception as exc:
            raise LedgerMismatchError(
                f"persisted trial integrity check failed: {exc}"
            ) from exc

    def _all_trials(self, c):
        rows = c.execute(
            "SELECT candidate_id,strategy_json,result_json,result_sha256,feasible,score FROM trials"
        ).fetchall()
        expected = {self._candidate_id(candidate) for candidate in self.candidates}
        if {r[0] for r in rows} != expected:
            raise RuntimeError(
                "search incomplete or candidate ledger mismatch; refusing to freeze"
            )
        byid = {r[0]: self._validate_trial_row(r) for r in rows}
        return rows, byid

    def _best_trial(self, rows, byid):
        feasible = [(r[0], byid[r[0]]) for r in rows if r[4]]
        if not feasible:
            raise NoFeasibleStrategyError(
                "no strategy meets precommitted development constraints"
            )
        feasible.sort(
            key=lambda p: (
                -p[1]["median_window_return_fraction"],
                -p[1]["mean_window_return_fraction"],
                p[1]["strategy"]["fast_period"],
                p[1]["strategy"]["slow_period"],
                p[1]["strategy"]["allow_short"],
            )
        )
        return feasible[0]

    def _validate_frozen(self, c, rows=None, byid=None):
        frozen = c.execute(
            "SELECT candidate_id,strategy_json,development_score,stress_json FROM frozen WHERE id=1"
        ).fetchone()
        if not frozen:
            return None
        try:
            if rows is None or byid is None:
                rows, byid = self._all_trials(c)
            cid, result = self._best_trial(rows, byid)
            if frozen[0] != cid or frozen[1] != _canonical(result["strategy"]):
                raise ValueError("frozen strategy is not the verified winner")
            if (
                isinstance(frozen[2], bool)
                or not isinstance(frozen[2], (int, float))
                or not math.isfinite(frozen[2])
                or frozen[2] != result["rank_score"]
            ):
                raise ValueError("frozen development score disagrees with winner")
            stress = json.loads(frozen[3])
            if stress != self._stress_report(
                engine.StrategyConfig(**result["strategy"])
            ):
                raise ValueError("frozen stress report is inconsistent")
            return frozen
        except Exception as exc:
            if isinstance(exc, LedgerMismatchError):
                raise
            raise LedgerMismatchError(
                f"persisted freeze integrity check failed: {exc}"
            ) from exc

    def _stress_report(self, strategy):
        reports = []
        for case in self.stress_cases:
            windows = self._evaluate_windows(
                strategy,
                spread_multiplier=case.spread_multiplier,
                slippage_multiplier=case.slippage_multiplier,
            )
            reports.append(
                {
                    "case": asdict(case),
                    "windows": windows,
                    "total_trades": sum(w["trades"] for w in windows),
                    "worst_window_drawdown_fraction": max(
                        w["max_drawdown_fraction"] for w in windows
                    ),
                    "mean_window_return_fraction": statistics.fmean(
                        w["return_fraction"] for w in windows
                    ),
                }
            )
        return reports

    def _holdout_result(self, strategy):
        """Evaluate the holdout once, after the durable attempt marker commits."""
        holdout_prior = self._holdout_prior(strategy)
        r = engine.run_backtest(
            self.splits.holdout,
            strategy,
            self.backtest_config,
            prior_bars=holdout_prior,
        )
        return {
            "bars": r.bars_tested,
            "start": self.splits.holdout[0].timestamp.isoformat(),
            "end": self.splits.holdout[-1].timestamp.isoformat(),
            "warmup_bars": len(holdout_prior),
            "trades": len(r.trades),
            "net_pnl": r.final_equity - self.backtest_config.initial_equity,
            "return_fraction": (r.final_equity - self.backtest_config.initial_equity)
            / self.backtest_config.initial_equity,
            "final_equity": r.final_equity,
            "max_drawdown": r.max_drawdown,
            "max_drawdown_fraction": r.max_drawdown_fraction,
            "trade_details": [_trade_payload(t) for t in r.trades],
            "strategy": asdict(strategy),
        }

    def _validate_holdout_report(self, result, strategy_data):
        """Validate persisted holdout shape/accounting without rerunning its test."""
        required = {
            "bars",
            "start",
            "end",
            "warmup_bars",
            "trades",
            "net_pnl",
            "return_fraction",
            "final_equity",
            "max_drawdown",
            "max_drawdown_fraction",
            "trade_details",
            "strategy",
        }
        if not isinstance(result, dict) or set(result) != required:
            raise ValueError("invalid holdout result shape")
        holdout = self.splits.holdout
        try:
            strategy = engine.StrategyConfig(**strategy_data)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid holdout strategy") from exc
        prior = self._holdout_prior(strategy)
        if (
            isinstance(result["bars"], bool)
            or not isinstance(result["bars"], int)
            or result["bars"] != len(holdout)
            or result["start"] != holdout[0].timestamp.isoformat()
            or result["end"] != holdout[-1].timestamp.isoformat()
            or isinstance(result["warmup_bars"], bool)
            or not isinstance(result["warmup_bars"], int)
            or result["warmup_bars"] != len(prior)
        ):
            raise ValueError("holdout segment metadata differs from protocol")
        if result["strategy"] != strategy_data:
            raise ValueError("holdout result strategy mismatch")
        metrics = (
            "net_pnl",
            "return_fraction",
            "final_equity",
            "max_drawdown",
            "max_drawdown_fraction",
        )
        for key in metrics:
            value = result[key]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"invalid holdout {key}")
        if result["max_drawdown"] < 0 or result["max_drawdown_fraction"] < 0:
            raise ValueError("holdout drawdown cannot be negative")
        initial = self.backtest_config.initial_equity
        if not math.isclose(
            result["final_equity"] - initial,
            result["net_pnl"],
            rel_tol=1e-12,
            abs_tol=1e-9,
        ):
            raise ValueError("holdout final equity and net P&L disagree")
        if not math.isclose(
            result["net_pnl"] / initial,
            result["return_fraction"],
            rel_tol=1e-12,
            abs_tol=1e-12,
        ):
            raise ValueError(
                "holdout return fraction disagrees with configured initial equity"
            )
        details = result["trade_details"]
        if (
            not isinstance(details, list)
            or isinstance(result["trades"], bool)
            or not isinstance(result["trades"], int)
            or result["trades"] != len(details)
        ):
            raise ValueError("holdout trade count disagrees with trade details")
        trade_fields = {
            "side",
            "entry_time",
            "exit_time",
            "entry_price",
            "exit_price",
            "quantity",
            "gross_pnl",
            "entry_commission",
            "exit_commission",
            "net_pnl",
            "exit_reason",
        }
        pnl = []
        for trade in details:
            if not isinstance(trade, dict) or set(trade) != trade_fields:
                raise ValueError("invalid holdout trade detail shape")
            if trade["side"] not in ("long", "short") or trade["exit_reason"] not in (
                "signal",
                "stop",
                "take_profit",
                "end_of_data",
            ):
                raise ValueError("invalid holdout trade detail labels")
            try:
                entry = datetime.fromisoformat(trade["entry_time"])
                exit = datetime.fromisoformat(trade["exit_time"])
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid holdout trade timestamps") from exc
            if (
                entry.tzinfo is None
                or exit.tzinfo is None
                or entry > exit
                or entry < holdout[0].timestamp
                or exit > holdout[-1].timestamp
            ):
                raise ValueError(
                    "holdout trade timestamps fall outside the scored segment"
                )
            amounts = (
                "entry_price",
                "exit_price",
                "quantity",
                "gross_pnl",
                "entry_commission",
                "exit_commission",
                "net_pnl",
            )
            for key in amounts:
                value = trade[key]
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                ):
                    raise ValueError(f"invalid holdout trade {key}")
            if (
                trade["entry_price"] <= 0
                or trade["exit_price"] <= 0
                or trade["quantity"] <= 0
                or trade["entry_commission"] < 0
                or trade["exit_commission"] < 0
            ):
                raise ValueError("invalid holdout trade accounting inputs")
            if not math.isclose(
                trade["gross_pnl"]
                - trade["entry_commission"]
                - trade["exit_commission"],
                trade["net_pnl"],
                rel_tol=1e-12,
                abs_tol=1e-9,
            ):
                raise ValueError("holdout trade gross/net P&L disagree")
            pnl.append(trade["net_pnl"])
        if not math.isclose(
            math.fsum(pnl), result["net_pnl"], rel_tol=1e-12, abs_tol=1e-9
        ):
            raise ValueError("holdout trade details disagree with net P&L")
        _canonical(result)

    def freeze_best(self):
        """Persist development winner and its development-only cost stress report."""
        with closing(self._connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            rows, byid = self._all_trials(c)
            frozen = self._validate_frozen(c, rows, byid)
            if frozen:
                c.commit()
                return json.loads(frozen[1])
            cid, result = self._best_trial(rows, byid)
            strategy = engine.StrategyConfig(**result["strategy"])
            stress = self._stress_report(strategy)
            c.execute(
                "INSERT INTO frozen VALUES(1,?,?,?,?)",
                (
                    cid,
                    _canonical(asdict(strategy)),
                    result["rank_score"],
                    _canonical(stress),
                ),
            )
            c.commit()
            return asdict(strategy)

    def evaluate_final_holdout(self):
        """Durably consume the holdout before evaluation; never retry an attempt."""
        with closing(self._connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            prior = c.execute("SELECT id FROM holdout WHERE id=1").fetchone()
            if prior:
                c.rollback()
                raise HoldoutAlreadyUsedError(
                    "final holdout already attempted; no second look permitted"
                )
            frozen = self._validate_frozen(c)
            if not frozen:
                c.rollback()
                raise RuntimeError(
                    "freeze the completed development search before holdout"
                )
            strategy_data = json.loads(frozen[1])
            strategy = engine.StrategyConfig(**strategy_data)
            c.execute(
                "INSERT INTO holdout(id,strategy_json,status,result_json,result_sha256) VALUES(1,?,'attempted',NULL,NULL)",
                (_canonical(asdict(strategy)),),
            )
            c.commit()
        # The committed attempt marker survives evaluator errors, process crashes,
        # and concurrent controllers. No exception path releases the holdout.
        result = self._holdout_result(strategy)
        result_json = _canonical(result)
        with closing(self._connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                "UPDATE holdout SET status='completed',result_json=?,result_sha256=? WHERE id=1 AND status='attempted'",
                (result_json, hashlib.sha256(result_json.encode()).hexdigest()),
            )
            if c.total_changes != 1:
                c.rollback()
                raise LedgerMismatchError("holdout attempt marker changed unexpectedly")
            c.commit()
        return result

    def report(self):
        """Return full provenance, development rankings, freeze/stress, and holdout status."""
        with closing(self._connect()) as c:
            rows = c.execute(
                "SELECT candidate_id,strategy_json,result_json,result_sha256,feasible,score FROM trials"
            ).fetchall()
            trials = [self._validate_trial_row(r) for r in rows]
            trials.sort(
                key=lambda r: (
                    not r["feasible"],
                    -r["median_window_return_fraction"],
                    -r["mean_window_return_fraction"],
                    r["strategy"]["fast_period"],
                    r["strategy"]["slow_period"],
                    r["strategy"]["allow_short"],
                )
            )
            frozen = (
                self._validate_frozen(c)
                if c.execute("SELECT 1 FROM frozen WHERE id=1").fetchone()
                else None
            )
            holdout = c.execute(
                "SELECT strategy_json,status,result_json,result_sha256 FROM holdout WHERE id=1"
            ).fetchone()
            if holdout:
                try:
                    if not frozen or holdout[0] != frozen[1]:
                        raise ValueError(
                            "holdout strategy differs from verified frozen strategy"
                        )
                    if holdout[1] == "attempted":
                        if holdout[2] is not None or holdout[3] is not None:
                            raise ValueError(
                                "attempt marker contains an unexpected result"
                            )
                    elif holdout[1] == "completed":
                        if (
                            hashlib.sha256(holdout[2].encode("utf-8")).hexdigest()
                            != holdout[3]
                        ):
                            raise ValueError("holdout result hash mismatch")
                        result = json.loads(holdout[2])
                        strategy_data = json.loads(holdout[0])
                        self._validate_holdout_report(result, strategy_data)
                    else:
                        raise ValueError("unknown holdout status")
                except Exception as exc:
                    raise LedgerMismatchError(
                        f"persisted holdout integrity check failed: {exc}"
                    ) from exc
        status = (
            "holdout_evaluated"
            if holdout and holdout[1] == "completed"
            else "holdout_attempted"
            if holdout
            else ("frozen_waiting_for_holdout" if frozen else "development_search")
        )
        return {
            "status": status,
            "provenance": {
                "dataset_sha256": self.dataset_hash,
                "protocol_sha256": self.protocol_hash,
                "engine_sha256": self.engine_hash,
                "controller_sha256": self.controller_hash,
                "bar_count": len(self.bars),
                "first_timestamp": self.bars[0].timestamp.isoformat(),
                "last_timestamp": self.bars[-1].timestamp.isoformat(),
                "train_fraction": self.protocol["train_fraction"],
                "validation_fraction": self.protocol["validation_fraction"],
                "backtest_costs": asdict(self.backtest_config),
                "constraints": asdict(self.constraints),
                "search_space": asdict(self.search_space),
                "development_windows": self.protocol["windows"],
                "warmup_protocol": self.protocol["warmup_protocol"],
                "max_lookback_bars": self.protocol["max_lookback_bars"],
                "max_windows_per_split": self.protocol["max_windows_per_split"],
                "ledger_version": self.LEDGER_VERSION,
                "validation_role": "selection_data_not_independent_confirmation",
                "rank_method": "feasible candidates: median development-window return, then mean; deterministic parameter tie-break; holdout excluded",
            },
            "search": {
                "candidates_declared": len(self.candidates),
                "trials_completed": len(trials),
                "feasible_count": sum(t["feasible"] for t in trials),
                "ranked_trials": trials,
            },
            "frozen": None
            if not frozen
            else {
                "strategy": json.loads(frozen[1]),
                "development_score": frozen[2],
                "stress_tests": json.loads(frozen[3]),
            },
            "holdout": {
                "used": bool(holdout),
                "attempted": bool(holdout),
                "result": None
                if not holdout or holdout[1] != "completed"
                else json.loads(holdout[2]),
                "result_sha256": None
                if not holdout or holdout[1] != "completed"
                else holdout[3],
            },
        }


def _bars_from_json(raw):
    if not isinstance(raw, list):
        raise ValueError("stdin must contain a JSON array of bars")
    bars = []
    for row in raw:
        if (
            not isinstance(row, dict)
            or not {"timestamp", "open", "high", "low", "close"}.issubset(row)
            or set(row) - {"timestamp", "open", "high", "low", "close", "spread"}
        ):
            raise ValueError(
                "each bar must have timestamp, open, high, low, close, and optional spread"
            )
        stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        bars.append(
            engine.Bar(
                stamp,
                row["open"],
                row["high"],
                row["low"],
                row["close"],
                row.get("spread"),
            )
        )
    return bars


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline FX research; no broker or order execution"
    )
    parser.add_argument("--ledger", default="research_ledger.sqlite3")
    parser.add_argument(
        "--proposals-json",
        default=None,
        help="bounded structured JSON parameter proposals",
    )
    parser.add_argument(
        "--evaluate-holdout",
        action="store_true",
        help="consume the one-time holdout after freezing",
    )
    args = parser.parse_args(argv)
    try:
        bars = _bars_from_json(json.load(sys.stdin))
        controller = ResearchController(
            bars, args.ledger, proposals_json=args.proposals_json
        )
        controller.run_search()
        controller.freeze_best()
        if args.evaluate_holdout:
            controller.evaluate_final_holdout()
        print(json.dumps(controller.report(), indent=2, sort_keys=True))
        return 0
    except Exception as exc:
        print(
            json.dumps({"error": type(exc).__name__, "message": str(exc)}),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
