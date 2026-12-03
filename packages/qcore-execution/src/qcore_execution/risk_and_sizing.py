"""Fixed PositionSizer (circuit-break caps weight to 0), Annualized ERC PortfolioOptimizer,
and Dual-Profile PreTradeComplianceEngine with per-product PB sum()."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import math
from collections.abc import Mapping

import numpy as np
from scipy.optimize import minimize

from qcore_contracts import round_buy_shares, to_canonical_symbol


@dataclass(frozen=True, slots=True)
class PositionSizeResult:
    symbol: str
    suggested_weight: float  # 建议仓位 (0.0 on circuit break!)
    target_shares: int
    circuit_broken: bool
    reason: str


class PositionSizer:
    """Decoupled volatility/Kelly position sizer with strict Fail-Closed circuit breaker."""

    def __init__(
        self,
        max_single_weight: float = 0.20,
        max_drawdown_break: float = 0.12,
        kelly_fraction: float = 0.25,
    ) -> None:
        self.max_single_weight = float(max_single_weight)
        self.max_drawdown_break = float(max_drawdown_break)
        self.kelly_fraction = float(kelly_fraction)

    def size_position(
        self,
        symbol: str,
        nav: float,
        price: float,
        win_prob: float,
        payoff_ratio: float,
        current_drawdown: float = 0.0,
        circuit_breaker_active: bool = False,
        asset_vol: float | None = None,
        target_vol: float | None = None,
    ) -> PositionSizeResult:
        canon = to_canonical_symbol(symbol)
        # P0 Fix: circuit breaker MUST overwrite suggested_weight (建议仓位) to 0.0 (sign-invariant drawdown)
        dd_mag = abs(float(current_drawdown)) if math.isfinite(current_drawdown) else self.max_drawdown_break
        if circuit_breaker_active or dd_mag >= self.max_drawdown_break:
            return PositionSizeResult(
                symbol=canon,
                suggested_weight=0.0,
                target_shares=0,
                circuit_broken=True,
                reason="CIRCUIT_BREAKER_ACTIVE",
            )

        if not (math.isfinite(nav) and nav > 0 and math.isfinite(price) and price > 0):
            return PositionSizeResult(canon, 0.0, 0, False, "INVALID_NAV_OR_PRICE")
        if not (0.0 < win_prob < 1.0 and payoff_ratio > 0.0):
            return PositionSizeResult(canon, 0.0, 0, False, "INVALID_EDGE_PARAMS")

        raw_kelly = win_prob - (1.0 - win_prob) / payoff_ratio
        if raw_kelly <= 0.0:
            return PositionSizeResult(canon, 0.0, 0, False, "NON_POSITIVE_KELLY")

        weight = float(min(self.max_single_weight, raw_kelly * self.kelly_fraction))
        if asset_vol is not None and target_vol is not None and asset_vol > 1e-6 and target_vol > 0:
            weight = min(weight, float(target_vol / asset_vol))
        raw_shares = int((nav * weight) // price)
        valid_shares = round_buy_shares(canon, raw_shares)
        actual_weight = float((valid_shares * price) / nav) if valid_shares > 0 else 0.0
        return PositionSizeResult(
            symbol=canon,
            suggested_weight=actual_weight,
            target_shares=valid_shares,
            circuit_broken=False,
            reason="OK" if valid_shares > 0 else "BELOW_MIN_LOT",
        )


class PortfolioSizer:
    """Synchronously scales multi-symbol weights to respect total gross exposure cap."""

    def __init__(self, max_total_weight: float = 0.95) -> None:
        self.max_total_weight = float(max_total_weight)

    def scale_weights(self, raw_weights: Mapping[str, float]) -> dict[str, float]:
        clean = {to_canonical_symbol(k): max(0.0, float(v)) for k, v in raw_weights.items() if math.isfinite(v)}
        total = sum(clean.values())
        if total <= self.max_total_weight or total <= 1e-12:
            return clean
        factor = self.max_total_weight / total
        return {k: v * factor for k, v in clean.items()}


class PortfolioOptimizer:
    """Equal Risk Contribution (ERC) optimizer using annualized covariance (cov * 252)
    and relative risk contribution objective."""

    def __init__(self, trading_days: int = 252, max_weight: float = 0.40) -> None:
        self.trading_days = int(trading_days)
        self.max_weight = float(max_weight)

    def optimize_erc(self, daily_cov: np.ndarray) -> np.ndarray:
        cov = np.asarray(daily_cov, dtype=float)
        if cov.ndim != 2 or cov.shape[0] != cov.shape[1] or cov.shape[0] == 0:
            raise ValueError("daily_cov must be a non-empty square matrix.")
        n = cov.shape[0]
        if n == 1:
            return np.array([1.0], dtype=float)

        # P0-6 Fix: Exclude zero-variance (suspended) assets, enforce SPD regularization, check res.success
        sym_cov = 0.5 * (cov + cov.T) * float(self.trading_days)
        diag = np.diag(sym_cov)
        active_idx = np.flatnonzero(np.isfinite(diag) & (diag > 1e-12))
        if len(active_idx) == 0:
            return np.zeros(n, dtype=float)
        if len(active_idx) == 1:
            out = np.zeros(n, dtype=float)
            out[active_idx[0]] = 1.0
            return out

        sub = sym_cov[np.ix_(active_idx, active_idx)]
        eigvals, eigvecs = np.linalg.eigh(sub)
        mean_eig = max(float(np.mean(np.maximum(eigvals, 0.0))), 1e-8)
        eigvals_reg = np.maximum(eigvals, 1e-6 * mean_eig)
        ann_cov = (eigvecs * eigvals_reg) @ eigvecs.T
        m = len(active_idx)
        target_rc = np.full(m, 1.0 / m, dtype=float)

        def objective(w: np.ndarray) -> float:
            port_var = float(w @ ann_cov @ w)
            if port_var <= 1e-15:
                return 1e6
            mrc = ann_cov @ w
            rel_rc = (w * mrc) / port_var
            diff = rel_rc - target_rc
            return float(np.dot(diff, diff))

        inv_vol = 1.0 / np.sqrt(np.diag(ann_cov))
        w0 = inv_vol / float(np.sum(inv_vol))
        upper = max(self.max_weight, 1.0 / m + 1e-6)
        bounds = [(0.0, min(1.0, upper)) for _ in range(m)]
        cons = [{"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}]
        res = minimize(objective, w0, method="SLSQP", bounds=bounds, constraints=cons, options={"ftol": 1e-12, "maxiter": 500})
        w_sub = np.clip(res.x, 0.0, 1.0) if res.success else w0
        s = float(np.sum(w_sub))
        w_sub = w_sub / s if s > 1e-12 else w0

        full_w = np.zeros(n, dtype=float)
        full_w[active_idx] = w_sub
        return full_w


class ComplianceProfile(StrEnum):
    LONG_ONLY_SWING = "LONG_ONLY_SWING"
    MARKET_NEUTRAL_HEDGE = "MARKET_NEUTRAL_HEDGE"


@dataclass(frozen=True, slots=True)
class ComplianceVerdict:
    passed: bool
    profile: ComplianceProfile
    gross_exposure: float
    net_exposure: float
    product_exposures: dict[str, float]
    violations: tuple[str, ...] = ()


class PreTradeComplianceEngine:
    """Dual-profile pre-trade compliance with per-product PB `sum()` aggregation."""

    def __init__(
        self,
        profile: ComplianceProfile = ComplianceProfile.LONG_ONLY_SWING,
        max_single_weight: float = 0.20,
        max_industry_weight: float = 0.35,
        max_product_exposure: float = 1.0,
        max_gross_exposure: float | None = None,
        max_abs_net_exposure: float | None = None,
    ) -> None:
        self.profile = profile
        self.max_single_weight = float(max_single_weight)
        self.max_industry_weight = float(max_industry_weight)
        self.max_product_exposure = float(max_product_exposure)
        if profile == ComplianceProfile.LONG_ONLY_SWING:
            self.max_gross = float(max_gross_exposure if max_gross_exposure is not None else 1.0)
            self.max_abs_net = float(max_abs_net_exposure if max_abs_net_exposure is not None else 1.0)
        else:
            self.max_gross = float(max_gross_exposure if max_gross_exposure is not None else 2.0)
            self.max_abs_net = float(max_abs_net_exposure if max_abs_net_exposure is not None else 0.15)

    def check_portfolio(
        self,
        weights: Mapping[str, float],
        industry_map: Mapping[str, str] | None = None,
        product_map: Mapping[str, str] | None = None,
    ) -> ComplianceVerdict:
        violations: list[str] = []
        gross = 0.0
        net = 0.0
        ind_agg: dict[str, float] = {}
        prod_agg: dict[str, float] = {}

        for sym, w in weights.items():
            fw = float(w)
            if not math.isfinite(fw):
                violations.append(f"NON_FINITE_WEIGHT:{sym}")
                continue
            if self.profile == ComplianceProfile.LONG_ONLY_SWING and fw < -1e-9:
                violations.append(f"SHORT_FORBIDDEN_IN_LONG_ONLY:{sym}={fw:.4f}")
            gross += abs(fw)
            net += fw
            if abs(fw) > self.max_single_weight + 1e-9:
                violations.append(f"SINGLE_CAP_BREACH:{sym}={abs(fw):.4f}>{self.max_single_weight:.4f}")

            if industry_map and sym in industry_map:
                ind = industry_map[sym]
                ind_agg[ind] = ind_agg.get(ind, 0.0) + abs(fw)
            if product_map and sym in product_map:
                prod = product_map[sym]
                # P0 Fix: Per-product PB exposure uses sum() across all symbols in product
                prod_agg[prod] = prod_agg.get(prod, 0.0) + abs(fw)

        if gross > self.max_gross + 1e-9:
            violations.append(f"GROSS_CAP_BREACH:{gross:.4f}>{self.max_gross:.4f}")
        if abs(net) > self.max_abs_net + 1e-9:
            violations.append(f"NET_EXPOSURE_BREACH:{abs(net):.4f}>{self.max_abs_net:.4f}")
        for ind, tot in ind_agg.items():
            if tot > self.max_industry_weight + 1e-9:
                violations.append(f"INDUSTRY_CAP_BREACH:{ind}={tot:.4f}>{self.max_industry_weight:.4f}")
        for prod, tot in prod_agg.items():
            if tot > self.max_product_exposure + 1e-9:
                violations.append(f"PRODUCT_PB_SUM_BREACH:{prod}={tot:.4f}>{self.max_product_exposure:.4f}")

        return ComplianceVerdict(
            passed=len(violations) == 0,
            profile=self.profile,
            gross_exposure=gross,
            net_exposure=net,
            product_exposures=prod_agg,
            violations=tuple(violations),
        )
