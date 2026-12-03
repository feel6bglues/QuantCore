"""PIT CNMM-QAR Quarterly Financial Panel, Financial Isolation & Structural Quality Engine (v2.5.0).

Upgrades in Iteration 2:
- Explicit A-share bank/insurer/broker exemption whitelist + zero/NaN gross_margin detector
  (fixes AkShare zero-filled bank fields).
- Direct cross-sectional CNMM-QAR Structural Quality Score (`qar_quality_score`) decoupled
  from 10-day price noise so low-frequency fundamentals are never drowned out.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Sequence

import numpy as np
import pandas as pd

from .ml_alpha import cross_section_rank_zscore

# Canonical A-share major banks, insurers, and securities firms (CSI 300 & large-cap financials)
KNOWN_FINANCIAL_CODES: frozenset[str] = frozenset({
    # Banks
    "000001", "002142", "600000", "600015", "600016", "600036", "600908", "600919",
    "600926", "601009", "601166", "601169", "601229", "601288", "601328", "601398",
    "601658", "601818", "601838", "601939", "601988", "601998", "601077", "601577",
    "601128", "601916", "002807", "002839", "002936", "002948", "002958", "002966",
    # Insurers
    "601318", "601319", "601336", "601601", "601628",
    # Securities / Brokers
    "000166", "000776", "002736", "300059", "600030", "600837", "600918", "600958",
    "600999", "601066", "601108", "601162", "601211", "601236", "601377", "601456",
    "601688", "601696", "601788", "601878", "601881", "601901", "601995", "600109",
    "000750", "000783", "002500", "002673", "002926", "600369", "601099", "601198",
})


@dataclass(frozen=True, slots=True)
class CNMMQARPanelResult:
    features: dict[str, np.ndarray]
    qar_quality_score: np.ndarray
    forensic_safe_mask: np.ndarray
    financial_exempt_mask: np.ndarray
    coverage_ratio: float


def build_pit_cnmm_qar_panel(
    fin_df: pd.DataFrame,
    dates: Sequence[str],
    symbols: Sequence[str],
    risk_z_cutoff: float = 0.8,
    qar_floor: float | None = -0.8,
    extra_financial_codes: Sequence[str] | None = None,
) -> CNMMQARPanelResult:
    """Align quarterly PIT financial records onto `(T, N)` daily grid with zero lookahead."""
    t_len = len(dates)
    n_len = len(symbols)
    date_idx = pd.to_datetime(list(dates))
    sym_to_col = {s: i for i, s in enumerate(symbols)}

    df = fin_df.copy()
    df["report_period"] = pd.to_datetime(df["report_period"])
    df["pit_effective_date"] = pd.to_datetime(df["pit_effective_date"])
    df = df[df["symbol"].isin(sym_to_col)].sort_values(["symbol", "report_period"])

    df["roe_eff"] = df["roe_deduct"].combine_first(df["roe"]) if "roe_deduct" in df.columns else df["roe"]
    df["roe_yoy_delta"] = df.groupby("symbol")["roe_eff"].diff(4)
    if "ar_days" in df.columns:
        prev_ar = df.groupby("symbol")["ar_days"].shift(4)
        df["dsri_proxy"] = np.where(
            np.isfinite(prev_ar) & (prev_ar > 1.0) & np.isfinite(df["ar_days"]),
            np.clip(df["ar_days"] / prev_ar, 0.2, 5.0),
            np.nan,
        )
    else:
        df["dsri_proxy"] = np.nan

    if "goodwill" in df.columns and "book_equity" in df.columns:
        df["goodwill_to_eq"] = np.where(
            np.isfinite(df["book_equity"]) & (df["book_equity"] > 1e6),
            np.clip(df["goodwill"].fillna(0.0) / df["book_equity"], 0.0, 2.0),
            0.0,
        )
    else:
        df["goodwill_to_eq"] = 0.0

    df["cash_conv"] = np.clip(df["ocf_to_np"], -5.0, 5.0) if "ocf_to_np" in df.columns else np.nan

    # Strictly causal PIT financial-institution exemption: configurable whitelist OR
    # expanding-window (up to pit_effective_date <= date[t]) structural zero/missing gross_margin & ar_days
    fin_codes = set(KNOWN_FINANCIAL_CODES)
    if extra_financial_codes:
        fin_codes.update(str(c).split(".")[0] for c in extra_financial_codes)
    fin_exempt_2d = np.zeros((t_len, n_len), dtype=bool)
    for idx_s, s in enumerate(symbols):
        if s.split(".")[0] in fin_codes:
            fin_exempt_2d[:, idx_s] = True

    metric_cols = [
        "roe_eff",
        "roa",
        "gross_margin",
        "ocf_to_rev",
        "cash_conv",
        "np_growth",
        "rev_growth",
        "roe_yoy_delta",
        "asset_turnover",
        "debt_ratio",
        "dsri_proxy",
        "goodwill_to_eq",
    ]
    mats: dict[str, np.ndarray] = {k: np.full((t_len, n_len), np.nan, dtype=np.float64) for k in metric_cols}
    # Normalize both axes to nanoseconds so the PIT alignment is unit-agnostic
    # (input may be datetime64[s]/[us]/[ns] or object date; pandas 3.x varies by source).
    date_ns = date_idx.as_unit("ns").asi8

    for sym, grp in df.groupby("symbol"):
        col_i = sym_to_col[sym]
        g = grp.sort_values(["pit_effective_date", "report_period"]).drop_duplicates(
            subset=["pit_effective_date"], keep="last"
        )
        eff_ns = g["pit_effective_date"].astype("datetime64[ns]").astype("int64").to_numpy()
        pos = np.searchsorted(eff_ns, date_ns, side="right") - 1
        valid_pos = pos >= 0
        if not np.any(valid_pos):
            continue
        p_idx = pos[valid_pos]
        for k in metric_cols:
            if k in g.columns:
                vals = g[k].to_numpy(dtype=np.float64)
                mats[k][valid_pos, col_i] = vals[p_idx]
        if not fin_exempt_2d[0, col_i]:
            n_rows = len(g)
            counts = np.arange(1, n_rows + 1, dtype=np.float64)
            gm_is_z = (g["gross_margin"].isna() | (g["gross_margin"].abs() < 1e-6)).to_numpy(dtype=np.float64) if "gross_margin" in g.columns else np.ones(n_rows, dtype=np.float64)
            ar_is_z = (g["ar_days"].isna() | (g["ar_days"].abs() < 1e-6)).to_numpy(dtype=np.float64) if "ar_days" in g.columns else np.ones(n_rows, dtype=np.float64)
            gm_ratio_cum = np.cumsum(gm_is_z) / counts
            ar_ratio_cum = np.cumsum(ar_is_z) / counts
            pit_ex = (gm_ratio_cum > 0.80) & (ar_ratio_cum > 0.80)
            fin_exempt_2d[valid_pos, col_i] = pit_ex[p_idx]

    # CNMM Forensic Risk Composite (strictly causal PIT financial exemption -> 0.0)
    forensic_risk = np.zeros((t_len, n_len), dtype=np.float64)
    non_fin_2d = ~fin_exempt_2d
    if np.any(non_fin_2d):
        for comp_name, weight in (
            ("dsri_proxy", 0.30),
            ("cash_conv", -0.30),
            ("goodwill_to_eq", 0.20),
            ("debt_ratio", 0.20),
        ):
            sub = np.where(non_fin_2d, mats[comp_name], np.nan)
            valid_r = np.any(np.isfinite(sub), axis=1)
            med = np.full((t_len, 1), np.nan, dtype=np.float64)
            mad = np.full((t_len, 1), np.nan, dtype=np.float64)
            if np.any(valid_r):
                med[valid_r] = np.nanmedian(sub[valid_r], axis=1, keepdims=True)
                mad[valid_r] = np.nanmedian(np.abs(sub[valid_r] - med[valid_r]), axis=1, keepdims=True) * 1.4826
            scale = np.where(np.isfinite(mad) & (mad > 1e-6), mad, 1.0)
            z = np.clip((sub - med) / scale, -4.0, 4.0)
            z = np.nan_to_num(z, nan=0.0)
            forensic_risk += np.where(non_fin_2d, weight * z, 0.0)

    forensic_safe = np.ones((t_len, n_len), dtype=bool)
    forensic_safe = np.where(non_fin_2d, forensic_risk < float(risk_z_cutoff), True)

    features = {
        "pit_roe": np.clip(mats["roe_eff"], -50.0, 80.0),
        "pit_roa": np.clip(mats["roa"], -30.0, 50.0),
        "pit_gross_margin": np.clip(mats["gross_margin"], -20.0, 98.0),
        "pit_ocf_to_rev": np.clip(mats["ocf_to_rev"], -100.0, 100.0),
        "pit_cash_conv": mats["cash_conv"],
        "pit_np_growth": np.clip(mats["np_growth"], -100.0, 300.0),
        "pit_rev_growth": np.clip(mats["rev_growth"], -80.0, 200.0),
        "pit_roe_delta": np.clip(mats["roe_yoy_delta"], -40.0, 40.0),
        "pit_cnmm_safety": -forensic_risk,
    }

    # Low-frequency Structural CNMM-QAR Quality Score (decoupled from 10d price noise)
    # Financial institutions get neutral 0.0 on gross_margin/roa so they compete fairly on ROE/Growth/Cash
    qar_weights = (
        ("pit_roe", 0.25),
        ("pit_roa", 0.15),
        ("pit_gross_margin", 0.15),
        ("pit_ocf_to_rev", 0.10),
        ("pit_np_growth", 0.15),
        ("pit_roe_delta", 0.10),
        ("pit_cnmm_safety", 0.10),
    )
    num = np.zeros((t_len, n_len), dtype=np.float64)
    den = np.zeros((t_len, n_len), dtype=np.float64)
    for fname, w in qar_weights:
        z_f = cross_section_rank_zscore(features[fname])
        if fname in ("pit_gross_margin", "pit_roa"):
            z_f = np.where(fin_exempt_2d, 0.0, z_f)
        fin_ok = np.isfinite(z_f)
        num[fin_ok] += w * z_f[fin_ok]
        den[fin_ok] += w

    qar_score = np.where(den > 0.30, num / np.where(den > 0.30, den, 1.0), np.nan)
    qar_score = cross_section_rank_zscore(qar_score)

    if qar_floor is not None:
        qar_bad = np.isfinite(qar_score) & (qar_score <= float(qar_floor))
        forensic_safe = np.where(non_fin_2d, forensic_safe & ~qar_bad, True)

    coverage = float(np.mean(np.isfinite(mats["roe_eff"])))
    return CNMMQARPanelResult(
        features=features,
        qar_quality_score=qar_score,
        forensic_safe_mask=forensic_safe,
        financial_exempt_mask=fin_exempt_2d[-1] if t_len > 0 else np.zeros(n_len, dtype=bool),
        coverage_ratio=round(coverage, 4),
    )
