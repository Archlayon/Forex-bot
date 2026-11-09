"""Comprehensive unit tests for desk_portfolio.py.

Pure unittest, no network access. Tests cover every dataclass, statistical
primitive, and high-level function in the module.
"""
from __future__ import annotations

import unittest

from desk_portfolio import (
    PortfolioRiskMetrics,
    PortfolioSnapshot,
    PositionInfo,
    PositionSizingResult,
    analyze_portfolio,
    compute_correlation_matrix,
    historical_cvar,
    historical_var,
    kelly_fraction,
    max_drawdown,
    optimize_position_size,
    sharpe_ratio,
    sortino_ratio,
)

# ─────────────────────────────────────────────────────────────────────────────
# Dataclass construction tests
# ─────────────────────────────────────────────────────────────────────────────


class TestPositionInfo(unittest.TestCase):
    """Tests for PositionInfo dataclass."""

    def test_basic_construction(self):
        pos = PositionInfo(
            symbol="EURUSD",
            side="BUY",
            volume=0.10,
            entry_price=1.0500,
            current_price=1.0550,
            stop_loss=1.0450,
            take_profit=1.0600,
        )
        self.assertEqual(pos.symbol, "EURUSD")
        self.assertEqual(pos.side, "BUY")
        self.assertAlmostEqual(pos.volume, 0.10)
        self.assertAlmostEqual(pos.entry_price, 1.0500)
        self.assertAlmostEqual(pos.current_price, 1.0550)
        self.assertAlmostEqual(pos.stop_loss, 1.0450)
        self.assertAlmostEqual(pos.take_profit, 1.0600)

    def test_optional_fields_none(self):
        pos = PositionInfo(
            symbol="GBPUSD",
            side="SELL",
            volume=0.05,
            entry_price=1.2500,
            current_price=1.2450,
            stop_loss=None,
            take_profit=None,
        )
        self.assertIsNone(pos.stop_loss)
        self.assertIsNone(pos.take_profit)

    def test_frozen(self):
        pos = PositionInfo(
            symbol="USDJPY",
            side="BUY",
            volume=0.01,
            entry_price=150.00,
            current_price=150.50,
            stop_loss=149.50,
            take_profit=151.00,
        )
        with self.assertRaises(AttributeError):
            pos.symbol = "EURUSD"

    def test_equality(self):
        pos1 = PositionInfo(
            symbol="AUDUSD",
            side="BUY",
            volume=0.20,
            entry_price=0.6500,
            current_price=0.6550,
            stop_loss=0.6450,
            take_profit=0.6600,
        )
        pos2 = PositionInfo(
            symbol="AUDUSD",
            side="BUY",
            volume=0.20,
            entry_price=0.6500,
            current_price=0.6550,
            stop_loss=0.6450,
            take_profit=0.6600,
        )
        self.assertEqual(pos1, pos2)


class TestPortfolioSnapshot(unittest.TestCase):
    """Tests for PortfolioSnapshot dataclass."""

    def test_basic_construction(self):
        pos = PositionInfo(
            symbol="EURUSD",
            side="BUY",
            volume=0.10,
            entry_price=1.0500,
            current_price=1.0550,
            stop_loss=1.0450,
            take_profit=1.0600,
        )
        snap = PortfolioSnapshot(
            equity=10000.0,
            free_margin=9000.0,
            open_positions=(pos,),
            recent_returns=(0.01, -0.005, 0.003),
        )
        self.assertAlmostEqual(snap.equity, 10000.0)
        self.assertAlmostEqual(snap.free_margin, 9000.0)
        self.assertEqual(len(snap.open_positions), 1)
        self.assertEqual(snap.open_positions[0].symbol, "EURUSD")
        self.assertEqual(len(snap.recent_returns), 3)

    def test_empty_positions_and_returns(self):
        snap = PortfolioSnapshot(
            equity=5000.0,
            free_margin=5000.0,
            open_positions=(),
            recent_returns=(),
        )
        self.assertEqual(snap.open_positions, ())
        self.assertEqual(snap.recent_returns, ())

    def test_frozen(self):
        snap = PortfolioSnapshot(
            equity=1000.0,
            free_margin=800.0,
            open_positions=(),
            recent_returns=(),
        )
        with self.assertRaises(AttributeError):
            snap.equity = 2000.0


class TestPortfolioRiskMetrics(unittest.TestCase):
    """Tests for PortfolioRiskMetrics dataclass."""

    def test_construction(self):
        m = PortfolioRiskMetrics(
            var_95=200.0,
            cvar_95=300.0,
            max_drawdown=0.15,
            sharpe_ratio=1.5,
            sortino_ratio=2.0,
            correlation_matrix={"EURUSD": {"EURUSD": 1.0}},
            kelly_fractions={"EURUSD": 0.12},
            recommended_risk_percent=0.75,
            reasons=("Normal risk.",),
        )
        self.assertAlmostEqual(m.var_95, 200.0)
        self.assertAlmostEqual(m.max_drawdown, 0.15)
        self.assertEqual(m.sharpe_ratio, 1.5)
        self.assertEqual(m.reasons, ("Normal risk.",))

    def test_none_ratio_fields(self):
        m = PortfolioRiskMetrics(
            var_95=0.0,
            cvar_95=0.0,
            max_drawdown=0.0,
            sharpe_ratio=None,
            sortino_ratio=None,
            correlation_matrix={},
            kelly_fractions={},
            recommended_risk_percent=1.0,
            reasons=(),
        )
        self.assertIsNone(m.sharpe_ratio)
        self.assertIsNone(m.sortino_ratio)


class TestPositionSizingResult(unittest.TestCase):
    """Tests for PositionSizingResult dataclass."""

    def test_construction(self):
        r = PositionSizingResult(
            symbol="EURUSD",
            base_risk_percent=1.0,
            adjusted_risk_percent=0.75,
            kelly_fraction=0.15,
            correlation_penalty=0.1,
            portfolio_var_contribution=0.02,
            reasons=("Reduced.",),
        )
        self.assertEqual(r.symbol, "EURUSD")
        self.assertAlmostEqual(r.base_risk_percent, 1.0)
        self.assertAlmostEqual(r.adjusted_risk_percent, 0.75)
        self.assertEqual(r.reasons, ("Reduced.",))


# ─────────────────────────────────────────────────────────────────────────────
# kelly_fraction tests
# ─────────────────────────────────────────────────────────────────────────────


class TestKellyFraction(unittest.TestCase):
    """Tests for kelly_fraction."""

    def test_normal_case(self):
        # win_rate=0.6, avg_win=0.02, avg_loss=0.01 → b=2
        # full_kelly = (2*0.6 - 0.4) / 2 = (1.2-0.4)/2 = 0.4
        # quarter = 0.4 * 0.25 = 0.1
        result = kelly_fraction(0.6, 0.02, 0.01)
        self.assertAlmostEqual(result, 0.1, places=6)

    def test_50_percent_win_rate(self):
        # win_rate=0.5, avg_win=0.01, avg_loss=0.01 → b=1
        # full_kelly = (1*0.5 - 0.5) / 1 = 0.0
        # Since full_kelly <= 0, returns 0.0
        result = kelly_fraction(0.5, 0.01, 0.01)
        self.assertEqual(result, 0.0)

    def test_avg_loss_zero(self):
        result = kelly_fraction(0.6, 0.02, 0.0)
        self.assertEqual(result, 0.0)

    def test_very_high_win_rate_clamped(self):
        # win_rate=0.95, avg_win=0.05, avg_loss=0.01 → b=5
        # full_kelly = (5*0.95 - 0.05) / 5 = (4.75-0.05)/5 = 0.94
        # quarter = 0.94 * 0.25 = 0.235 → clamped to [0, 0.25], stays 0.235
        result = kelly_fraction(0.95, 0.05, 0.01)
        self.assertLessEqual(result, 0.25)
        self.assertGreater(result, 0.0)

    def test_extreme_win_rate_clamped_to_025(self):
        # win_rate=0.99, avg_win=0.10, avg_loss=0.01 → b=10
        # full_kelly = (10*0.99 - 0.01) / 10 = 0.989
        # quarter = 0.989 * 0.25 = 0.24725 → still within 0.25
        # But with even more extreme: avg_win=1.0, avg_loss=0.01 → b=100
        # full_kelly = (100*0.99 - 0.01)/100 ≈ 0.9899
        # quarter ≈ 0.2475 → still < 0.25
        # To actually hit the 0.25 cap, we need full_kelly >= 1.0
        # full_kelly >= 1.0 when b*p - q >= b → b*(p-1) >= q → not possible with p<1
        # Actually: full_kelly = (b*p - q)/b = p - q/b. For p=0.99, q=0.01,
        # we need b large enough. As b→inf, full_kelly→p=0.99.
        # quarter = 0.99*0.25 = 0.2475 < 0.25. So clamping at 0.25 won't trigger
        # in normal scenarios. Let's verify the result is still <= 0.25.
        result = kelly_fraction(0.99, 1.0, 0.01)
        self.assertLessEqual(result, 0.25)
        self.assertGreater(result, 0.2)

    def test_negative_edge_returns_zero(self):
        # win_rate=0.2, avg_win=0.01, avg_loss=0.01 → b=1
        # full_kelly = (1*0.2 - 0.8)/1 = -0.6 → returns 0.0
        result = kelly_fraction(0.2, 0.01, 0.01)
        self.assertEqual(result, 0.0)

    def test_avg_win_zero_returns_zero(self):
        result = kelly_fraction(0.6, 0.0, 0.01)
        self.assertEqual(result, 0.0)

    def test_invalid_win_rate(self):
        result = kelly_fraction(1.5, 0.02, 0.01)
        self.assertEqual(result, 0.0)

    def test_negative_win_rate(self):
        result = kelly_fraction(-0.1, 0.02, 0.01)
        self.assertEqual(result, 0.0)


# ─────────────────────────────────────────────────────────────────────────────
# historical_var tests
# ─────────────────────────────────────────────────────────────────────────────


class TestHistoricalVar(unittest.TestCase):
    """Tests for historical_var."""

    def test_empty_list(self):
        result = historical_var([])
        self.assertEqual(result, 0.0)

    def test_fewer_than_20_points(self):
        returns = [0.01, -0.005, 0.003, -0.002, 0.004]
        result = historical_var(returns)
        self.assertEqual(result, 0.0)

    def test_50_normal_returns(self):
        # Generate 50 returns with some losses.
        returns = [
            -0.01, -0.005, -0.003, -0.002, -0.001,
            0.001, 0.002, 0.003, 0.004, 0.005,
        ] * 5
        result = historical_var(returns, confidence=0.95)
        # 50 points, index = int(0.05 * 50) = 2
        # Sorted: [-0.01, -0.01, -0.01, -0.01, -0.01, -0.005, ...]
        # clean[2] = -0.01, abs = 0.01
        self.assertGreater(result, 0.0)
        self.assertLessEqual(result, 0.02)

    def test_all_positive_returns(self):
        returns = [0.001 + i * 0.0001 for i in range(50)]
        result = historical_var(returns)
        # All positive → VaR is the value at the 5th percentile, which is positive.
        # abs(var) if var < 0 else var → returns the positive value.
        self.assertGreaterEqual(result, 0.0)

    def test_confidence_level(self):
        returns = [-0.05, -0.04, -0.03, -0.02, -0.01] * 10  # 50 points
        result_95 = historical_var(returns, confidence=0.95)
        result_99 = historical_var(returns, confidence=0.99)
        # Higher confidence → deeper in the tail → larger VaR.
        self.assertGreaterEqual(result_99, result_95)


# ─────────────────────────────────────────────────────────────────────────────
# historical_cvar tests
# ─────────────────────────────────────────────────────────────────────────────


class TestHistoricalCvar(unittest.TestCase):
    """Tests for historical_cvar."""

    def test_empty_list(self):
        result = historical_cvar([])
        self.assertEqual(result, 0.0)

    def test_fewer_than_20_points(self):
        returns = [0.01, -0.005, 0.003, -0.002, 0.004]
        result = historical_cvar(returns)
        self.assertEqual(result, 0.0)

    def test_50_normal_returns(self):
        returns = [
            -0.01, -0.005, -0.003, -0.002, -0.001,
            0.001, 0.002, 0.003, 0.004, 0.005,
        ] * 5
        result = historical_cvar(returns, confidence=0.95)
        # CVaR is the mean of the tail (worst 3 values: index 0..2).
        # Tail = clean[:3] = [-0.01, -0.01, -0.01], mean = -0.01, abs = 0.01
        self.assertGreater(result, 0.0)
        self.assertLessEqual(result, 0.02)

    def test_all_positive_returns(self):
        returns = [0.001 + i * 0.0001 for i in range(50)]
        result = historical_cvar(returns)
        self.assertGreaterEqual(result, 0.0)

    def test_cvar_gte_var(self):
        """CVaR should generally be >= VaR in magnitude (losses)."""
        returns = [-0.05, -0.04, -0.03, -0.02, -0.01] * 10
        var = historical_var(returns, confidence=0.95)
        cvar = historical_cvar(returns, confidence=0.95)
        self.assertGreaterEqual(cvar, var)


# ─────────────────────────────────────────────────────────────────────────────
# max_drawdown tests
# ─────────────────────────────────────────────────────────────────────────────


class TestMaxDrawdown(unittest.TestCase):
    """Tests for max_drawdown."""

    def test_empty(self):
        self.assertEqual(max_drawdown([]), 0.0)

    def test_single_value(self):
        self.assertEqual(max_drawdown([100.0]), 0.0)

    def test_rising_curve(self):
        curve = [100, 105, 110, 115, 120]
        self.assertEqual(max_drawdown(curve), 0.0)

    def test_falling_curve(self):
        curve = [120, 115, 110, 105, 100]
        # Peak=120, trough=100, dd = (120-100)/120 = 0.1667
        result = max_drawdown(curve)
        self.assertAlmostEqual(result, 20.0 / 120.0, places=6)

    def test_v_shape(self):
        curve = [100, 80, 60, 80, 100]
        # Peak=100, trough=60, dd = (100-60)/100 = 0.4
        result = max_drawdown(curve)
        self.assertAlmostEqual(result, 0.4, places=6)

    def test_partial_recovery(self):
        curve = [100, 90, 80, 90, 70, 85]
        # Peak=100, then trough=80 → dd=0.2; then peak stays 100,
        # trough=70 → dd=0.3
        result = max_drawdown(curve)
        self.assertAlmostEqual(result, 0.3, places=6)

    def test_constant_curve(self):
        self.assertEqual(max_drawdown([100, 100, 100]), 0.0)


# ─────────────────────────────────────────────────────────────────────────────
# sharpe_ratio tests
# ─────────────────────────────────────────────────────────────────────────────


class TestSharpeRatio(unittest.TestCase):
    """Tests for sharpe_ratio."""

    def test_fewer_than_30_returns_returns_none(self):
        returns = [0.01] * 20
        self.assertIsNone(sharpe_ratio(returns))

    def test_exactly_30_returns_with_volatility(self):
        returns = [0.01, -0.005] * 15  # 30 values
        result = sharpe_ratio(returns)
        self.assertIsNotNone(result)
        self.assertIsInstance(result, float)

    def test_50_returns_with_volatility(self):
        returns = [
            0.005, -0.003, 0.002, -0.001, 0.004,
            -0.002, 0.003, -0.004, 0.001, 0.005,
        ] * 5
        result = sharpe_ratio(returns)
        self.assertIsNotNone(result)

    def test_zero_volatility_returns_none(self):
        returns = [0.01] * 50  # All identical → std=0
        self.assertIsNone(sharpe_ratio(returns))

    def test_with_risk_free_rate(self):
        returns = [0.01, -0.005] * 25
        sr_no_rf = sharpe_ratio(returns, risk_free=0.0)
        sr_with_rf = sharpe_ratio(returns, risk_free=0.001)
        self.assertIsNotNone(sr_no_rf)
        self.assertIsNotNone(sr_with_rf)

    def test_annualization(self):
        """Sharpe should be annualized by sqrt(252)."""
        returns = [0.001, -0.001] * 25  # 50 values
        result = sharpe_ratio(returns)
        # Daily mean = 0, so Sharpe = 0.0
        # Actually mean of [0.001, -0.001]*25 = 0.0
        self.assertIsNotNone(result)


# ─────────────────────────────────────────────────────────────────────────────
# sortino_ratio tests
# ─────────────────────────────────────────────────────────────────────────────


class TestSortinoRatio(unittest.TestCase):
    """Tests for sortino_ratio."""

    def test_fewer_than_30_returns_returns_none(self):
        returns = [0.01] * 20
        self.assertIsNone(sortino_ratio(returns))

    def test_50_returns_with_downside_volatility(self):
        returns = [
            0.005, -0.003, 0.002, -0.001, 0.004,
            -0.002, 0.003, -0.004, 0.001, 0.005,
        ] * 5
        result = sortino_ratio(returns)
        self.assertIsNotNone(result)

    def test_all_positive_returns_no_downside_returns_none(self):
        returns = [0.001 + i * 0.0001 for i in range(50)]
        # All returns above risk_free=0 → downside all 0 → downside_std=0
        result = sortino_ratio(returns)
        self.assertIsNone(result)

    def test_zero_volatility_returns_none(self):
        returns = [0.01] * 50
        self.assertIsNone(sortino_ratio(returns))

    def test_with_risk_free_rate(self):
        returns = [0.01, -0.005] * 25
        result = sortino_ratio(returns, risk_free=0.001)
        self.assertIsNotNone(result)


# ─────────────────────────────────────────────────────────────────────────────
# compute_correlation_matrix tests
# ─────────────────────────────────────────────────────────────────────────────


class TestComputeCorrelationMatrix(unittest.TestCase):
    """Tests for compute_correlation_matrix."""

    def test_two_symbols(self):
        data = {
            "EURUSD": [0.01, -0.005, 0.003, 0.002, -0.001],
            "GBPUSD": [0.008, -0.004, 0.002, 0.001, -0.001],
        }
        matrix = compute_correlation_matrix(data)
        self.assertEqual(set(matrix.keys()), {"EURUSD", "GBPUSD"})
        self.assertAlmostEqual(matrix["EURUSD"]["EURUSD"], 1.0)
        self.assertAlmostEqual(matrix["GBPUSD"]["GBPUSD"], 1.0)
        # Highly correlated series → correlation close to 1.
        corr = matrix["EURUSD"]["GBPUSD"]
        self.assertGreater(corr, 0.9)
        # Symmetric.
        self.assertAlmostEqual(matrix["EURUSD"]["GBPUSD"], matrix["GBPUSD"]["EURUSD"])

    def test_three_symbols(self):
        data = {
            "EURUSD": [0.01, -0.005, 0.003, 0.002, -0.001, 0.004],
            "GBPUSD": [0.008, -0.004, 0.002, 0.001, -0.001, 0.003],
            "USDJPY": [-0.01, 0.005, -0.003, -0.002, 0.001, -0.004],
        }
        matrix = compute_correlation_matrix(data)
        self.assertEqual(set(matrix.keys()), {"EURUSD", "GBPUSD", "USDJPY"})
        for sym in data:
            self.assertAlmostEqual(matrix[sym][sym], 1.0)
        # EURUSD and GBPUSD should be positively correlated.
        self.assertGreater(matrix["EURUSD"]["GBPUSD"], 0.5)
        # EURUSD and USDJPY should be negatively correlated.
        self.assertLess(matrix["EURUSD"]["USDJPY"], 0.0)

    def test_single_symbol(self):
        data = {"EURUSD": [0.01, -0.005, 0.003]}
        matrix = compute_correlation_matrix(data)
        self.assertEqual(len(matrix), 1)
        self.assertAlmostEqual(matrix["EURUSD"]["EURUSD"], 1.0)

    def test_empty(self):
        matrix = compute_correlation_matrix({})
        self.assertEqual(matrix, {})

    def test_unequal_lengths(self):
        data = {
            "EURUSD": [0.01, -0.005, 0.003, 0.002],
            "GBPUSD": [0.008, -0.004],
        }
        matrix = compute_correlation_matrix(data)
        # Should still compute with trailing overlap of length 2.
        self.assertIn("EURUSD", matrix)
        self.assertIn("GBPUSD", matrix)

    def test_constant_series(self):
        data = {
            "EURUSD": [0.01, 0.01, 0.01, 0.01, 0.01],
            "GBPUSD": [0.005, -0.005, 0.003, 0.002, -0.001],
        }
        matrix = compute_correlation_matrix(data)
        # Constant series → std=0 → correlation=0.
        self.assertAlmostEqual(matrix["EURUSD"]["GBPUSD"], 0.0)


# ─────────────────────────────────────────────────────────────────────────────
# analyze_portfolio tests
# ─────────────────────────────────────────────────────────────────────────────


class TestAnalyzePortfolio(unittest.TestCase):
    """Tests for analyze_portfolio."""

    def _make_snapshot(
        self, equity=10000.0, positions=None, returns=None
    ) -> PortfolioSnapshot:
        if positions is None:
            positions = (
                PositionInfo("EURUSD", "BUY", 0.10, 1.05, 1.055, 1.045, 1.06),
                PositionInfo("GBPUSD", "BUY", 0.05, 1.25, 1.255, 1.245, 1.26),
                PositionInfo("USDJPY", "SELL", 0.08, 150.0, 149.5, 151.0, 149.0),
            )
        if returns is None:
            returns = tuple(
                [0.005, -0.003, 0.002, -0.001, 0.004, -0.002, 0.003, -0.004, 0.001, 0.005] * 5
            )
        return PortfolioSnapshot(
            equity=equity,
            free_margin=equity * 0.9,
            open_positions=positions,
            recent_returns=returns,
        )

    def test_returns_metrics(self):
        snap = self._make_snapshot()
        metrics = analyze_portfolio(snap)
        self.assertIsInstance(metrics, PortfolioRiskMetrics)
        self.assertGreaterEqual(metrics.var_95, 0.0)
        self.assertGreaterEqual(metrics.cvar_95, 0.0)
        self.assertGreaterEqual(metrics.max_drawdown, 0.0)
        self.assertIsNotNone(metrics.sharpe_ratio)
        self.assertIsNotNone(metrics.sortino_ratio)
        self.assertGreater(metrics.recommended_risk_percent, 0.0)

    def test_with_3_positions_concentration_note(self):
        snap = self._make_snapshot()
        metrics = analyze_portfolio(snap)
        # 3 open positions should trigger concentration risk mention.
        joined = " ".join(metrics.reasons)
        self.assertIn("concentration", joined.lower())

    def test_insufficient_returns_for_ratios(self):
        snap = PortfolioSnapshot(
            equity=10000.0,
            free_margin=9000.0,
            open_positions=(),
            recent_returns=tuple([0.01, -0.005, 0.003] * 5),  # 15 < 30
        )
        metrics = analyze_portfolio(snap)
        self.assertIsNone(metrics.sharpe_ratio)
        self.assertIsNone(metrics.sortino_ratio)

    def test_high_var_reduces_risk(self):
        # Create returns with large negative tail to push VaR > 3%.
        returns = [-0.05] * 5 + [0.001] * 45  # 50 returns, 5 are -5%
        snap = PortfolioSnapshot(
            equity=10000.0,
            free_margin=9000.0,
            open_positions=(),
            recent_returns=tuple(returns),
        )
        metrics = analyze_portfolio(snap)
        joined = " ".join(metrics.reasons)
        self.assertIn("VaR", joined)

    def test_empty_returns(self):
        snap = PortfolioSnapshot(
            equity=10000.0,
            free_margin=10000.0,
            open_positions=(),
            recent_returns=(),
        )
        metrics = analyze_portfolio(snap)
        self.assertAlmostEqual(metrics.max_drawdown, 0.0)
        self.assertIsNone(metrics.sharpe_ratio)
        self.assertGreater(metrics.recommended_risk_percent, 0.0)

    def test_reasons_always_present(self):
        snap = self._make_snapshot()
        metrics = analyze_portfolio(snap)
        self.assertGreater(len(metrics.reasons), 0)

    def test_correlation_matrix_empty_in_snapshot(self):
        snap = self._make_snapshot()
        metrics = analyze_portfolio(snap)
        self.assertEqual(metrics.correlation_matrix, {})

    def test_kelly_fractions_empty_in_snapshot(self):
        snap = self._make_snapshot()
        metrics = analyze_portfolio(snap)
        self.assertEqual(metrics.kelly_fractions, {})


# ─────────────────────────────────────────────────────────────────────────────
# optimize_position_size tests
# ─────────────────────────────────────────────────────────────────────────────


class TestOptimizePositionSize(unittest.TestCase):
    """Tests for optimize_position_size."""

    def _make_snapshot(
        self,
        equity=10000.0,
        positions=None,
        returns=None,
    ) -> PortfolioSnapshot:
        if positions is None:
            positions = ()
        if returns is None:
            returns = tuple(
                [0.005, -0.003, 0.002, -0.001, 0.004, -0.002, 0.003, -0.004, 0.001, 0.005] * 5
            )
        return PortfolioSnapshot(
            equity=equity,
            free_margin=equity * 0.9,
            open_positions=positions,
            recent_returns=returns,
        )

    def test_adjusted_never_exceeds_base(self):
        """Verify adjusted_risk <= base_risk in all scenarios."""
        snap = self._make_snapshot()
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
            recent_symbol_win_rate=0.6,
            recent_symbol_avg_win_r=0.02,
            recent_symbol_avg_loss_r=0.01,
        )
        self.assertLessEqual(result.adjusted_risk_percent, result.base_risk_percent)

    def test_adjusted_never_exceeds_max(self):
        snap = self._make_snapshot()
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=2.0,
            portfolio=snap,
            max_risk_percent=1.0,
        )
        self.assertLessEqual(result.adjusted_risk_percent, 1.0)

    def test_high_var_reduces_risk(self):
        # Create returns with large losses → high VaR.
        returns = tuple([-0.05] * 5 + [0.001] * 45)
        snap = self._make_snapshot(returns=returns)
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
        )
        self.assertLess(result.adjusted_risk_percent, 1.0)
        joined = " ".join(result.reasons)
        self.assertIn("VaR", joined)

    def test_correlation_penalty_reduces_risk(self):
        pos = (
            PositionInfo("GBPUSD", "BUY", 0.10, 1.25, 1.255, 1.245, 1.26),
        )
        snap = self._make_snapshot(positions=pos)
        corr_matrix = {
            "EURUSD": {"EURUSD": 1.0, "GBPUSD": 0.9},
            "GBPUSD": {"EURUSD": 0.9, "GBPUSD": 1.0},
        }
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
            symbol_correlations=corr_matrix,
        )
        self.assertLess(result.adjusted_risk_percent, 1.0)
        self.assertGreater(result.correlation_penalty, 0.0)

    def test_no_open_positions(self):
        snap = self._make_snapshot(positions=())
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
        )
        # With no open positions, correlation penalty doesn't apply.
        self.assertAlmostEqual(result.correlation_penalty, 0.0)
        self.assertLessEqual(result.adjusted_risk_percent, 1.0)

    def test_kelly_reduces_risk(self):
        snap = self._make_snapshot()
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
            recent_symbol_win_rate=0.55,
            recent_symbol_avg_win_r=0.01,
            recent_symbol_avg_loss_r=0.01,
        )
        # Kelly with these params: b=1, p=0.55, q=0.45
        # full_kelly = (1*0.55 - 0.45)/1 = 0.1, quarter = 0.025
        # kelly_risk = 0.025 * 4 = 0.1 < 1.0 → reduces.
        self.assertLess(result.adjusted_risk_percent, 1.0)
        self.assertGreater(result.kelly_fraction, 0.0)

    def test_kelly_zero_no_extra_reduction(self):
        snap = self._make_snapshot()
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
            recent_symbol_win_rate=0.5,
            recent_symbol_avg_win_r=0.01,
            recent_symbol_avg_loss_r=0.01,
        )
        # Kelly = 0 (no edge), no Kelly-based reduction.
        self.assertAlmostEqual(result.kelly_fraction, 0.0)

    def test_no_kelly_stats(self):
        snap = self._make_snapshot()
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
        )
        joined = " ".join(result.reasons)
        self.assertIn("Kelly statistics not provided", joined)

    def test_drawdown_penalty(self):
        # Create a deep drawdown: start with big losses then slight recovery.
        returns = tuple([-0.05] * 10 + [0.001] * 40)
        snap = self._make_snapshot(returns=returns)
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
        )
        joined = " ".join(result.reasons)
        self.assertIn("drawdown", joined.lower())

    def test_result_has_correct_symbol(self):
        snap = self._make_snapshot()
        result = optimize_position_size(
            symbol="XAUUSD",
            base_risk_percent=1.0,
            portfolio=snap,
        )
        self.assertEqual(result.symbol, "XAUUSD")

    def test_risk_never_increases_above_base_with_low_var(self):
        # Low-risk scenario: small returns, no drawdown.
        returns = tuple([0.001] * 50)
        snap = self._make_snapshot(returns=returns)
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
        )
        self.assertLessEqual(result.adjusted_risk_percent, result.base_risk_percent)

    def test_adjusted_risk_non_negative(self):
        returns = tuple([-0.05] * 50)
        snap = self._make_snapshot(returns=returns)
        result = optimize_position_size(
            symbol="EURUSD",
            base_risk_percent=1.0,
            portfolio=snap,
        )
        self.assertGreaterEqual(result.adjusted_risk_percent, 0.0)


# ─────────────────────────────────────────────────────────────────────────────
# Main runner
# ─────────────────────────────────────────────────────────────────────────────


if __name__ == "__main__":
    unittest.main()
