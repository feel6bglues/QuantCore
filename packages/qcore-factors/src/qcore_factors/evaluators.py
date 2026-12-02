"""Mode A (Cross-Sectional Rank-IC + Newey-West HAC) and Mode B (Within-Event + Daily Block Bootstrap).

P0 Fixes enforced on entry:
- Zero imports from `portfolio` / `qcore_execution` (cuts legacy `mode_b:26` violation).
- Mode B strictly stratifies **Within-Event** (compares top vs bottom factor quantiles inside
  the SAME `(event_type, trade_date)` cohort rather than pooling events vs non-events).
- Replaces invalid i.i.d. `mannwhitneyu` with **Daily Moving Block Bootstrap** preserving
  cross-sectional clustering and multi-day holding-period serial correlation.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional

import numpy as np
import pandas as pd
from scipy import stats


@dataclass(frozen=True, slots=True)
class ModeAResult:
    n_days: int
    mean_rank_ic: float
    ic_std: float
    icir: float
    nw_tstat: float
    nw_pvalue: float
    hac_lag: int
    daily_ic: pd.Series


@dataclass(frozen=True, slots=True)
class ModeBResult:
    n_event_days: int
    n_events: int
    mean_within_event_spread: float
    bootstrap_se: float
    bootstrap_tstat: float
    bootstrap_pvalue_two_sided: float
    ci_95_low: float
    ci_95_high: float
    block_size: int
    n_boot: int


def newey_west_tstat(series: np.ndarray, max_lag: Optional[int] = None) -> tuple[float, float, int]:
    """Compute Newey-West HAC t-statistic and two-sided p-value for the mean of a 1D series."""
    arr = np.asarray(series, dtype=float)
    arr = arr[np.isfinite(arr)]
    t_len = len(arr)
    if t_len < 3:
        return 0.0, 1.0, 0

    mean_val = float(np.mean(arr))
    u = arr - mean_val
    if max_lag is None:
        lag = max(1, int(math.floor(4.0 * ((t_len / 100.0) ** (2.0 / 9.0)))))
    else:
        lag = max(0, min(int(max_lag), t_len - 2))

    gamma0 = float(np.dot(u, u) / t_len)
    lrv = gamma0
    for k in range(1, lag + 1):
        weight = 1.0 - k / (lag + 1.0)
        cov_k = float(np.dot(u[k:], u[:-k]) / t_len)
        lrv += 2.0 * weight * cov_k

    lrv = max(lrv, 1e-18)
    se = math.sqrt(lrv / t_len)
    if se <= 1e-15:
        return 0.0, 1.0, lag
    tstat = mean_val / se
    pval = float(2.0 * (1.0 - stats.t.cdf(abs(tstat), df=max(1, t_len - 1))))
    return float(tstat), pval, lag


def evaluate_mode_a_cross_section(
    factor_panel: pd.DataFrame,
    forward_return_panel: pd.DataFrame,
    min_cross_section: int = 10,
    hac_lag: Optional[int] = None,
) -> ModeAResult:
    """Evaluate cross-sectional daily Spearman Rank-IC with Newey-West HAC inference."""
    dates = factor_panel.index.intersection(forward_return_panel.index)
    syms = factor_panel.columns.intersection(forward_return_panel.columns)

    ic_vals = []
    ic_dates = []
    for dt in dates:
        f_row = pd.to_numeric(factor_panel.loc[dt, syms], errors="coerce")
        r_row = pd.to_numeric(forward_return_panel.loc[dt, syms], errors="coerce")
        mask = f_row.notna() & r_row.notna()
        if int(mask.sum()) < min_cross_section:
            continue
        fx = f_row[mask].to_numpy(dtype=float)
        rx = r_row[mask].to_numpy(dtype=float)
        if np.std(fx) <= 1e-12 or np.std(rx) <= 1e-12:
            continue
        rho, _ = stats.spearmanr(fx, rx)
        if np.isfinite(rho):
            ic_vals.append(float(rho))
            ic_dates.append(dt)

    ic_series = pd.Series(ic_vals, index=ic_dates, dtype=float)
    if len(ic_series) < 3:
        return ModeAResult(
            n_days=len(ic_series),
            mean_rank_ic=0.0,
            ic_std=0.0,
            icir=0.0,
            nw_tstat=0.0,
            nw_pvalue=1.0,
            hac_lag=0,
            daily_ic=ic_series,
        )

    mean_ic = float(ic_series.mean())
    std_ic = float(ic_series.std(ddof=1))
    icir = float(mean_ic / std_ic) if std_ic > 1e-12 else 0.0
    tstat, pval, lag_used = newey_west_tstat(ic_series.to_numpy(dtype=float), max_lag=hac_lag)
    return ModeAResult(
        n_days=len(ic_series),
        mean_rank_ic=mean_ic,
        ic_std=std_ic,
        icir=icir,
        nw_tstat=tstat,
        nw_pvalue=pval,
        hac_lag=lag_used,
        daily_ic=ic_series,
    )


def evaluate_mode_b_within_event(
    events_df: pd.DataFrame,
    factor_col: str = "factor_value",
    return_col: str = "forward_return",
    date_col: str = "trade_date",
    event_type_col: str = "event_type",
    quantile: float = 0.3,
    min_cohort_size: int = 4,
    block_size: int = 5,
    n_boot: int = 2000,
    seed: int = 42,
) -> ModeBResult:
    """Strictly stratified Within-Event Mode B evaluator with Daily Moving Block Bootstrap.

    For each `(trade_date, event_type)` stratum with at least `min_cohort_size` events,
    computes the return spread `mean(top_q) - mean(bottom_q)` strictly within that event cohort,
    aggregates to daily event spreads, and performs a Moving Block Bootstrap across days.
    """
    required = {factor_col, return_col, date_col, event_type_col}
    missing = required - set(events_df.columns)
    if missing:
        raise ValueError(f"events_df missing required columns: {sorted(missing)}")

    df = events_df[[date_col, event_type_col, factor_col, return_col]].dropna().copy()
    if df.empty:
        return ModeBResult(0, 0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, block_size, n_boot)

    stratum_spreads = []
    used_events = 0
    for (dt, _etype), grp in df.groupby([date_col, event_type_col], sort=True):
        if len(grp) < min_cohort_size:
            continue
        f_vals = grp[factor_col].to_numpy(dtype=float)
        r_vals = grp[return_col].to_numpy(dtype=float)
        k = max(1, int(math.floor(len(grp) * quantile)))
        order = np.argsort(f_vals)
        low_mean = float(np.mean(r_vals[order[:k]]))
        high_mean = float(np.mean(r_vals[order[-k:]]))
        stratum_spreads.append((dt, high_mean - low_mean))
        used_events += len(grp)

    if not stratum_spreads:
        return ModeBResult(0, 0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, block_size, n_boot)

    daily_df = pd.DataFrame(stratum_spreads, columns=["date", "spread"])
    daily_spreads = daily_df.groupby("date", sort=True)["spread"].mean().to_numpy(dtype=float)
    n_days = len(daily_spreads)
    obs_mean = float(np.mean(daily_spreads))

    if n_days < 3:
        return ModeBResult(n_days, used_events, obs_mean, 0.0, 0.0, 1.0, obs_mean, obs_mean, block_size, n_boot)

    eff_block = max(1, min(int(block_size), n_days))
    n_blocks = int(math.ceil(n_days / eff_block))
    max_start = max(1, n_days - eff_block + 1)
    rng = np.random.default_rng(seed)

    # Centered series for null hypothesis H0: mean == 0
    centered = daily_spreads - obs_mean
    boot_means = np.empty(n_boot, dtype=float)
    null_means = np.empty(n_boot, dtype=float)

    for b in range(n_boot):
        starts = rng.integers(0, max_start, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + eff_block) for s in starts])[:n_days]
        boot_means[b] = float(np.mean(daily_spreads[idx]))
        null_means[b] = float(np.mean(centered[idx]))

    se = float(np.std(boot_means, ddof=1))
    tstat = float(obs_mean / se) if se > 1e-12 else 0.0
    pval = float((np.sum(np.abs(null_means) >= abs(obs_mean)) + 1.0) / (n_boot + 1.0))
    ci_low, ci_high = np.percentile(boot_means, [2.5, 97.5])

    return ModeBResult(
        n_event_days=n_days,
        n_events=used_events,
        mean_within_event_spread=obs_mean,
        bootstrap_se=se,
        bootstrap_tstat=tstat,
        bootstrap_pvalue_two_sided=pval,
        ci_95_low=float(ci_low),
        ci_95_high=float(ci_high),
        block_size=eff_block,
        n_boot=int(n_boot),
    )
