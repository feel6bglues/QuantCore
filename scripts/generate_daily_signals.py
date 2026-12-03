#!/usr/bin/env python3
"""Stage C Daily Signal Generator (closes E2E Audit Defect #4 / v3.1.0).

Reads `data_lake/` via `MarketLakeReader`, ranks active symbols by 20-day turnover (avoiding
alphabetical prefix truncation), scores each tier (`58% Tier1_LargeMid / 32% Tier2_SmallMain /
10% Tier3_STAR`, auto-renormalized over available tiers) with strictly causal L2/L3 features +
CNMM-QAR + survival gate + `v2.9.5 A1` `DynamicRiskController`, validates via
`PreTradeComplianceEngine`, and atomically writes `signals/latest_signals.json`.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
for pkg in (
    "qcore-contracts",
    "qcore-infra",
    "qcore-data",
    "qcore-analytics",
    "qcore-factors",
    "qcore-ai",
    "qcore-execution",
):
    p = str((REPO_ROOT / "packages" / pkg / "src").resolve())
    if p not in sys.path:
        sys.path.insert(0, p)

from qcore_analytics.panel_tensor import ContiguousPanelTensor, compute_panel_features_2d  # noqa: E402
from qcore_data import FreshnessValidator, MarketLakeReader  # noqa: E402
from qcore_execution import (  # noqa: E402
    ComplianceProfile,
    DynamicRiskController,
    HysteresisRebalancer,
    PreTradeComplianceEngine,
    compute_survival_mask,
    diversify_weights_by_correlation,
)
from qcore_factors import build_pit_cnmm_qar_panel  # noqa: E402
from qcore_infra import atomic_write_json  # noqa: E402


def _score_tier(
    bars: pd.DataFrame,
    fin_df: pd.DataFrame | None,
    *,
    lookback_days: int,
    target_vol_ann: float,
    max_single_weight: float,
) -> tuple[dict[str, float], str, float]:
    dates = sorted(pd.to_datetime(bars["date"].unique()))[-lookback_days:]
    date_strs = tuple(str(pd.Timestamp(d).date()) for d in dates)
    active_syms = sorted(bars["symbol"].unique())
    if len(dates) < 30 or len(active_syms) < 5:
        return {}, "INSUFFICIENT_DATA", 0.0

    piv = {
        col: np.ascontiguousarray(
            bars.pivot(index="date", columns="symbol", values=col)
            .reindex(index=dates, columns=active_syms)
            .to_numpy(dtype=np.float64)
        )
        for col in ("open", "high", "low", "close", "volume", "amount")
    }
    vm = (
        (piv["close"] > 0)
        & np.isfinite(piv["close"])
        & (piv["open"] > 0)
        & np.isfinite(piv["open"])
        & (piv["volume"] > 0)
        & np.isfinite(piv["volume"])
    )
    panel = ContiguousPanelTensor(
        dates=date_strs,
        symbols=tuple(active_syms),
        open=piv["open"],
        high=piv["high"],
        low=piv["low"],
        close=piv["close"],
        volume=piv["volume"],
        amount=piv["amount"],
        valid_mask=vm,
    )

    c = panel.close
    ret1 = np.full_like(c, np.nan)
    ret1[1:] = c[1:] / np.where(c[:-1] > 0, c[:-1], np.nan) - 1.0
    ret1_clean = np.where(np.abs(ret1) < 1.5, ret1, np.nan)
    valid_r1 = np.where(vm & np.isfinite(ret1_clean), ret1_clean, 0.0)
    cnt_r1 = np.sum(vm & np.isfinite(ret1_clean), axis=1)
    ew_d = np.where(cnt_r1 > 0, np.sum(valid_r1, axis=1) / np.maximum(cnt_r1, 1), 0.0)
    bench = 1000.0 * np.cumprod(1.0 + ew_d)

    surv_mask = compute_survival_mask(c, panel.amount, min_adv20_cny=2.0e7, max_dd250=-0.65)
    feats = compute_panel_features_2d(panel, index_close=bench)
    vol20 = -feats["low_vol20"]

    last_i = len(dates) - 1
    safe_last = vm[last_i] & surv_mask[last_i]
    tech_score = np.nan_to_num(feats["low_vol20"][last_i], nan=0.0) * 0.5 + np.nan_to_num(feats["rel_str20"][last_i], nan=0.0) * 0.5

    if fin_df is not None and not fin_df.empty:
        cnmm = build_pit_cnmm_qar_panel(fin_df, date_strs, active_syms, risk_z_cutoff=0.8, qar_floor=-0.8)
        safe_last = safe_last & cnmm.forensic_safe_mask[last_i]
        qar_last = np.nan_to_num(cnmm.qar_quality_score[last_i], nan=0.0)
        final_score = 0.65 * tech_score + 0.35 * qar_last
    else:
        final_score = tech_score

    reb = HysteresisRebalancer(buy_top_q=0.10, hold_top_q=0.35, max_weight=max_single_weight, min_holdings=min(15, len(active_syms)))
    dec = reb.rebalance(np.zeros(len(active_syms), dtype=np.float64), final_score, vol20[last_i], safe_last, safe_last)
    bw = dec.target_weights
    if len(dates) >= 45:
        bw = diversify_weights_by_correlation(bw, np.nan_to_num(ret1_clean, nan=0.0)[-40:], max_weight=max_single_weight, penalty_strength=0.60)

    b_ma20 = float(pd.Series(bench).rolling(20).mean().iloc[-1])
    b_ma60 = float(pd.Series(bench).rolling(60).mean().iloc[-1]) if len(bench) >= 60 else b_ma20
    b_ma120 = float(pd.Series(bench).rolling(120).mean().iloc[-1]) if len(bench) >= 120 else b_ma60
    b_ma200 = float(pd.Series(bench).rolling(200).mean().iloc[-1]) if len(bench) >= 200 else b_ma120
    neg_ew = np.where(ew_d < 0.0, ew_d, 0.0)
    b_dvol20 = float(np.sqrt(pd.Series(neg_ew * neg_ew).rolling(20).mean().iloc[-1] * 252.0))
    b_ret10 = float(bench[-1] / bench[-11] - 1.0) if len(bench) > 11 else 0.0

    ctrl = DynamicRiskController(
        target_vol_ann=target_vol_ann,
        soft_dd_thresh=-0.10,
        hard_dd_thresh=-0.16,
        bear_min_exposure=0.20,
        breakout_ret10_thresh=0.05,
        breakout_vol_floor=0.75,
        bull_vol_floor=0.70,
    )
    rdec = ctrl.evaluate_day(bench[-1], b_ma20, b_ma60, b_ma120, b_ma200, b_dvol20, portfolio_dd=0.0, bench_ret10=b_ret10)
    tier_w = {active_syms[j]: float(bw[j] * rdec.target_equity_exposure) for j in range(len(active_syms)) if bw[j] > 1e-6}
    return tier_w, rdec.regime, rdec.target_equity_exposure


def generate_daily_signals(
    lake_dir: Path,
    out_json: Path,
    *,
    lookback_days: int = 260,
    max_symbols: int = 0,
    as_of_date: date | None = None,
    max_single_weight: float = 0.05,
) -> dict[str, Any]:
    """Compute 3-tier (`58/32/10`) daily target weights & tradable prices and write `latest_signals.json`."""
    sla_path = lake_dir / "pre_market_sla.json"
    if sla_path.exists():
        FreshnessValidator.assert_sla_green(sla_path)

    reader = MarketLakeReader(lake_dir)
    end_dt = as_of_date or date.today()
    start_dt = end_dt - timedelta(days=int(lookback_days * 1.6))

    # Determine active liquid symbols from recent 20-day turnover (NEVER alphabetical prefix truncation!)
    recent_raw = reader.load_bars(None, start_date=end_dt - timedelta(days=35), end_date=end_dt, include_delisted=False, adjust="none")
    if recent_raw.empty:
        raise RuntimeError(f"No recent OHLCV bars found in {lake_dir}")

    adv20 = recent_raw.groupby("symbol")["amount"].mean().sort_values(ascending=False)
    ranked_syms = list(adv20.index)
    if max_symbols > 0:
        ranked_syms = ranked_syms[:max_symbols]

    star_syms = [s for s in ranked_syms if s.startswith(("688", "689"))]
    non_star = [s for s in ranked_syms if not s.startswith(("688", "689"))]
    # Liquidity-ranked split: top 800 non-STAR -> Tier1_LargeMid (58%), remainder -> Tier2_SmallMain (32%), STAR -> Tier3 (10%)
    t1_syms = non_star[:800]
    t2_syms = non_star[800:]

    has_gbbq = (lake_dir / "gbbq.parquet").exists()
    adj_mode = "hfq" if has_gbbq else "none"
    qar_path = lake_dir / "pit_cnmm_qar.parquet"
    fin_df = pd.read_parquet(qar_path) if qar_path.exists() else None

    tier_specs = [
        ("Tier1_LargeMid", t1_syms, 0.58, 0.20),
        ("Tier2_SmallMain", t2_syms, 0.32, 0.20),
        ("Tier3_STAR", star_syms, 0.10, 0.28),
    ]
    tier_outputs: list[tuple[str, float, dict[str, float], str, float]] = []
    for name, syms_t, anchor_w, t_vol in tier_specs:
        if len(syms_t) < 5:
            continue
        bars_t = reader.load_bars(syms_t, start_date=start_dt, end_date=end_dt, include_delisted=False, adjust=adj_mode)
        if bars_t.empty:
            continue
        tw, reg, exp = _score_tier(bars_t, fin_df, lookback_days=lookback_days, target_vol_ann=t_vol, max_single_weight=max_single_weight)
        if tw:
            tier_outputs.append((name, anchor_w, tw, reg, exp))

    if not tier_outputs:
        raise RuntimeError("No tier produced valid target weights.")

    anchor_sum = sum(item[1] for item in tier_outputs)
    blended_w: dict[str, float] = {}
    tier_regimes: dict[str, str] = {}
    blended_exp = 0.0
    for name, anchor_w, tw, reg, exp in tier_outputs:
        scale = anchor_w / anchor_sum
        tier_regimes[name] = reg
        blended_exp += scale * exp
        for sym, w in tw.items():
            blended_w[sym] = blended_w.get(sym, 0.0) + scale * w

    latest_dt = recent_raw["date"].max()
    prev_dts = sorted(recent_raw["date"].unique())
    prev_dt = prev_dts[-2] if len(prev_dts) >= 2 else latest_dt
    df_lat = recent_raw[recent_raw["date"] == latest_dt].set_index("symbol")
    df_prv = recent_raw[recent_raw["date"] == prev_dt].set_index("symbol")

    raw_weights = {s: round(w, 6) for s, w in blended_w.items() if w > 1e-6 and s in df_lat.index}

    # Pre-trade compliance check (single-name limit strictly enforced; board-level concentration guard)
    boards = {s: ("STAR" if s.startswith(("688", "689")) else ("BSE" if s.endswith(".BJ") else "MAIN_GEM")) for s in raw_weights}
    comp = PreTradeComplianceEngine(
        profile=ComplianceProfile.LONG_ONLY_SWING,
        max_single_weight=max_single_weight + 1e-4,
        max_industry_weight=1.0,
    )
    verdict = comp.check_portfolio(raw_weights, industry_map=boards)
    if not verdict.passed:
        raise RuntimeError(f"PreTradeComplianceEngine rejected generated signals: {verdict.violations}")

    payload = {
        "trade_date": str(pd.Timestamp(latest_dt).date()),
        "tier_regimes": tier_regimes,
        "target_equity_exposure": round(blended_exp, 4),
        "n_targets": len(raw_weights),
        "target_weights": raw_weights,
        "open_prices": {s: round(float(df_lat.loc[s, "open"]), 4) for s in raw_weights},
        "close_prices": {s: round(float(df_lat.loc[s, "close"]), 4) for s in raw_weights},
        "prev_closes": {s: round(float(df_prv.loc[s, "close"]), 4) for s in raw_weights if s in df_prv.index},
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_json, payload)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="QuantCore Stage C 3-Tier (58/32/10) Daily Signal Generator")
    parser.add_argument("--lake-dir", type=Path, default=REPO_ROOT / "data_lake")
    parser.add_argument("--out-signals", type=Path, default=REPO_ROOT / "signals/latest_signals.json")
    parser.add_argument("--max-symbols", type=int, default=0, help="0 = full active universe ranked by 20d liquidity")
    args = parser.parse_args()
    res = generate_daily_signals(args.lake_dir, args.out_signals, max_symbols=args.max_symbols)
    print(json.dumps({
        "trade_date": res["trade_date"],
        "tier_regimes": res["tier_regimes"],
        "target_equity_exposure": res["target_equity_exposure"],
        "n_targets": res["n_targets"],
        "out_signals": str(args.out_signals),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
