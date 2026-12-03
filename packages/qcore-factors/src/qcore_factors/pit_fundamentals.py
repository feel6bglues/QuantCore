"""Point-in-Time (PIT) fundamental bridge, real market-cap PE/PB, TTM Z_CNMM, and rolling Ohlson.

P0 Fixes enforced on entry:
- Effective date strictly uses formal announcement date `ann_date + 1` trading day;
  NEVER falls back to earnings forecast/preview (`forecast_date`).
- Preserves restatement flags (`is_restated`) and selects the latest available filing
  whose effective date <= `as_of_date`.
- PE_TTM / PB_MRQ strictly use unadjusted real historical market cap (`raw_close * total_shares`)
  divided by TTM net profit / MRQ book equity.
- `Z_CNMM` uses TTM flow numerators (requires >= 4 quarterly reports) and explicit per-industry
  MAD robust scaling parameters (`IndustryMADParams`) — Fail-Closed if missing.
- `RollingOhlsonModel` fits strictly causal rolling OLS windows (zero full-sample lookahead).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import math
from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd

from qcore_contracts import DataContractError, TradeCalendarProtocol, to_canonical_symbol


@dataclass(frozen=True, slots=True)
class IndustryMADParams:
    """Per-industry robust standardization parameters (median and MAD)."""

    industry_code: str
    medians: Mapping[str, float]
    mads: Mapping[str, float]
    as_of_date: date | None = None


@dataclass(frozen=True, slots=True)
class PITValuationSnapshot:
    symbol: str
    as_of_date: date
    effective_date: date
    report_period: date
    is_restated: bool
    market_cap_cny: float
    pe_ttm: float | None
    pb_mrq: float | None


@dataclass(frozen=True, slots=True)
class ZCNMMResult:
    symbol: str
    as_of_date: date
    z_score: float
    components: Mapping[str, float]
    is_high_risk: bool
    reason: str = ""


@dataclass(frozen=True, slots=True)
class OhlsonValuationResult:
    symbol: str
    as_of_date: date
    intrinsic_value_per_share: float
    market_price: float
    value_to_price: float
    omega_persistence: float
    window_used: int


def _next_trading_day(d: date, calendar: TradeCalendarProtocol | None) -> date:
    if calendar is not None:
        return calendar.next_trading_day(d)
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


class PITFinancialBridge:
    """Strict Point-in-Time financial statement selector (ann_date + 1 trading day)."""

    REQUIRED_COLUMNS = {"symbol", "report_period", "ann_date"}

    def __init__(self, calendar: TradeCalendarProtocol | None = None) -> None:
        self._calendar = calendar

    def filter_as_of(
        self,
        filings: pd.DataFrame,
        as_of_date: date,
        symbol: str | None = None,
    ) -> pd.DataFrame:
        """Return PIT-valid filings with effective_date = next_trading_day(ann_date) <= as_of_date.

        Rows with missing `ann_date` (even if `forecast_date` exists) are strictly dropped.
        When restated filings exist for the same `(symbol, report_period)`, the latest filing
        available on or before `as_of_date` is retained with `is_restated` preserved.
        """
        missing = self.REQUIRED_COLUMNS - set(filings.columns)
        if missing:
            raise DataContractError(f"PIT filings missing required columns: {sorted(missing)}")

        df = filings.copy()
        df["symbol"] = df["symbol"].astype(str).map(to_canonical_symbol)
        if symbol is not None:
            canon = to_canonical_symbol(symbol)
            df = df[df["symbol"] == canon]

        # Strictly drop missing formal ann_date — NEVER fall back to forecast_date / preview_date.
        df = df[df["ann_date"].notna()].copy()
        if df.empty:
            return df

        df["ann_date"] = pd.to_datetime(df["ann_date"]).dt.date
        df["report_period"] = pd.to_datetime(df["report_period"]).dt.date
        df["effective_date"] = df["ann_date"].map(lambda d: _next_trading_day(d, self._calendar))

        if "is_restated" not in df.columns:
            df["is_restated"] = False
        else:
            df["is_restated"] = df["is_restated"].fillna(False).astype(bool)

        valid = df[df["effective_date"] <= as_of_date].copy()
        if valid.empty:
            return valid

        # Keep latest filing per (symbol, report_period), preferring restated if same ann_date
        valid = valid.sort_values(
            by=["symbol", "report_period", "effective_date", "is_restated"],
            ascending=[True, True, True, True],
        )
        valid = valid.drop_duplicates(subset=["symbol", "report_period"], keep="last")
        return valid.reset_index(drop=True)

    def compute_ttm_flow(
        self,
        filings: pd.DataFrame,
        symbol: str,
        as_of_date: date,
        flow_col: str,
    ) -> float | None:
        """Sum the latest 4 distinct quarterly flow values available PIT as of `as_of_date`."""
        valid = self.filter_as_of(filings, as_of_date=as_of_date, symbol=symbol)
        if flow_col not in valid.columns or len(valid) < 4:
            return None
        tail4 = valid.sort_values("report_period").tail(4)
        vals = pd.to_numeric(tail4[flow_col], errors="coerce").to_numpy(dtype=float)
        if not np.all(np.isfinite(vals)):
            return None
        return float(np.sum(vals))


def compute_pit_pe_pb(
    filings: pd.DataFrame,
    symbol: str,
    as_of_date: date,
    raw_close: float,
    total_shares: float,
    calendar: TradeCalendarProtocol | None = None,
) -> PITValuationSnapshot | None:
    """Compute PIT PE_TTM and PB_MRQ using real unadjusted market cap (`raw_close * total_shares`)."""
    if not (math.isfinite(raw_close) and raw_close > 0 and math.isfinite(total_shares) and total_shares > 0):
        raise DataContractError("raw_close and total_shares must be positive finite numbers.")

    bridge = PITFinancialBridge(calendar=calendar)
    valid = bridge.filter_as_of(filings, as_of_date=as_of_date, symbol=symbol)
    if valid.empty:
        return None

    latest = valid.sort_values("report_period").iloc[-1]
    market_cap = float(raw_close * total_shares)

    net_profit_ttm = bridge.compute_ttm_flow(filings, symbol, as_of_date, "net_profit_q")
    pe_ttm: float | None = None
    if net_profit_ttm is not None and net_profit_ttm > 0:
        pe_ttm = float(market_cap / net_profit_ttm)

    pb_mrq: float | None = None
    if "book_equity" in valid.columns and pd.notna(latest["book_equity"]):
        book_eq = float(latest["book_equity"])
        if math.isfinite(book_eq) and book_eq > 0:
            pb_mrq = float(market_cap / book_eq)

    return PITValuationSnapshot(
        symbol=to_canonical_symbol(symbol),
        as_of_date=as_of_date,
        effective_date=latest["effective_date"],
        report_period=latest["report_period"],
        is_restated=bool(latest["is_restated"]),
        market_cap_cny=market_cap,
        pe_ttm=pe_ttm,
        pb_mrq=pb_mrq,
    )


class ZCNMMCalculator:
    """China A-share forensic financial distress/manipulation score (Z_CNMM).

    Uses TTM flow ratios (OCF/NP, Accruals/Assets, Receivables/Revenue, Debt/Assets)
    standardized via injected per-industry MAD parameters (Fail-Closed if missing).
    """

    FEATURES = ("accrual_ratio", "receivables_to_rev", "ocf_to_net_profit", "debt_to_assets")
    WEIGHTS = {
        "accrual_ratio": 0.35,
        "receivables_to_rev": 0.30,
        "ocf_to_net_profit": -0.20,  # Higher cash conversion lowers risk
        "debt_to_assets": 0.15,
    }

    def __init__(self, risk_threshold: float = 1.5) -> None:
        self.risk_threshold = float(risk_threshold)

    def score_single(
        self,
        filings: pd.DataFrame,
        symbol: str,
        as_of_date: date,
        industry_mad: IndustryMADParams | None,
        calendar: TradeCalendarProtocol | None = None,
    ) -> ZCNMMResult:
        canon = to_canonical_symbol(symbol)
        if industry_mad is None or (industry_mad.as_of_date is not None and industry_mad.as_of_date != as_of_date):
            return ZCNMMResult(
                symbol=canon,
                as_of_date=as_of_date,
                z_score=float("nan"),
                components={},
                is_high_risk=True,
                reason="FAIL_CLOSED_MISSING_INDUSTRY_MAD",
            )

        bridge = PITFinancialBridge(calendar=calendar)
        valid = bridge.filter_as_of(filings, as_of_date=as_of_date, symbol=canon)
        if len(valid) < 4:
            return ZCNMMResult(
                symbol=canon,
                as_of_date=as_of_date,
                z_score=float("nan"),
                components={},
                is_high_risk=True,
                reason="FAIL_CLOSED_INSUFFICIENT_TTM_QUARTERS",
            )

        rev_ttm = bridge.compute_ttm_flow(filings, canon, as_of_date, "revenue_q")
        np_ttm = bridge.compute_ttm_flow(filings, canon, as_of_date, "net_profit_q")
        ocf_ttm = bridge.compute_ttm_flow(filings, canon, as_of_date, "ocf_q")
        latest = valid.sort_values("report_period").iloc[-1]

        total_assets = float(latest.get("total_assets", float("nan")))
        total_liab = float(latest.get("total_liabilities", float("nan")))
        receivables = float(latest.get("accounts_receivable", float("nan")))

        if (
            rev_ttm is None
            or np_ttm is None
            or ocf_ttm is None
            or not (math.isfinite(total_assets) and total_assets > 0)
            or not (math.isfinite(rev_ttm) and rev_ttm > 0)
            or not math.isfinite(total_liab)
            or not math.isfinite(receivables)
        ):
            return ZCNMMResult(
                symbol=canon,
                as_of_date=as_of_date,
                z_score=float("nan"),
                components={},
                is_high_risk=True,
                reason="FAIL_CLOSED_INVALID_FINANCIAL_INPUTS",
            )

        raw_feats = {
            "accrual_ratio": (np_ttm - ocf_ttm) / total_assets,
            "receivables_to_rev": receivables / rev_ttm,
            "ocf_to_net_profit": (ocf_ttm / (np_ttm + 1e-6)) if np_ttm > 0 else min(0.0, ocf_ttm / (abs(np_ttm) + 1e-6)),
            "debt_to_assets": total_liab / total_assets,
        }

        z_comps: dict[str, float] = {}
        z_total = 0.0
        for feat in self.FEATURES:
            if feat not in industry_mad.medians or feat not in industry_mad.mads:
                return ZCNMMResult(
                    symbol=canon,
                    as_of_date=as_of_date,
                    z_score=float("nan"),
                    components={},
                    is_high_risk=True,
                    reason=f"FAIL_CLOSED_MISSING_MAD_KEY:{feat}",
                )
            med = float(industry_mad.medians[feat])
            mad = float(industry_mad.mads[feat])
            scale = max(mad * 1.4826, 1e-6)
            z_val = float(np.clip((raw_feats[feat] - med) / scale, -5.0, 5.0))
            z_comps[feat] = z_val
            z_total += self.WEIGHTS[feat] * z_val

        return ZCNMMResult(
            symbol=canon,
            as_of_date=as_of_date,
            z_score=float(z_total),
            components=z_comps,
            is_high_risk=bool(z_total >= self.risk_threshold),
            reason="OK",
        )


class RollingOhlsonModel:
    """Strictly causal rolling-window Ohlson (1995) residual income valuation model."""

    def __init__(
        self,
        cost_of_equity: float = 0.09,
        window: int = 8,
        min_periods: int = 4,
    ) -> None:
        if cost_of_equity <= 0:
            raise ValueError("cost_of_equity must be positive.")
        if window < min_periods or min_periods < 3:
            raise ValueError("window must be >= min_periods >= 3.")
        self.r = float(cost_of_equity)
        self.window = int(window)
        self.min_periods = int(min_periods)

    def evaluate_series(
        self,
        book_value_ps: Sequence[float],
        eps_ttm: Sequence[float],
        market_price: Sequence[float],
        dates: Sequence[date],
        symbol: str,
    ) -> list[OhlsonValuationResult]:
        """Estimate intrinsic value at each t using ONLY observations [max(0, t-window+1)..t]."""
        bv = np.asarray(book_value_ps, dtype=float)
        eps = np.asarray(eps_ttm, dtype=float)
        px = np.asarray(market_price, dtype=float)
        n = len(bv)
        if not (len(eps) == len(px) == len(dates) == n):
            raise DataContractError("Input sequences for RollingOhlsonModel must have equal length.")

        # Abnormal earnings: x_t^a = eps_t - r * bv_{t-1}
        xa = np.full(n, np.nan, dtype=float)
        for t in range(1, n):
            if math.isfinite(eps[t]) and math.isfinite(bv[t - 1]):
                xa[t] = eps[t] - self.r * bv[t - 1]

        canon = to_canonical_symbol(symbol)
        results: list[OhlsonValuationResult] = []
        for t in range(n):
            start = max(1, t - self.window + 1)
            seg = xa[start : t + 1]
            valid_mask = np.isfinite(seg)
            seg_valid = seg[valid_mask]
            if len(seg_valid) < self.min_periods or not (math.isfinite(bv[t]) and math.isfinite(px[t]) and px[t] > 0):
                continue

            # Causal AR(1) with intercept (demeaned) to avoid upward bias on persistent ROE
            x_prev = seg_valid[:-1]
            x_curr = seg_valid[1:]
            xp_c = x_prev - float(np.mean(x_prev))
            xc_c = x_curr - float(np.mean(x_curr))
            denom = float(np.dot(xp_c, xp_c))
            if denom <= 1e-12:
                omega = 0.5
            else:
                omega = float(np.clip(np.dot(xp_c, xc_c) / denom, 0.0, 0.95))

            alpha1 = omega / (1.0 + self.r - omega)
            intrinsic = float(max(0.0, bv[t] + alpha1 * seg_valid[-1]))
            results.append(
                OhlsonValuationResult(
                    symbol=canon,
                    as_of_date=dates[t],
                    intrinsic_value_per_share=intrinsic,
                    market_price=float(px[t]),
                    value_to_price=float(intrinsic / px[t]),
                    omega_persistence=omega,
                    window_used=len(seg_valid),
                )
            )
        return results
