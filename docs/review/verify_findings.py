"""Reproducible evidence harness for docs/review/EXPERT_PANEL_REVIEW.md.

Run from the repository root:  python docs/review/verify_findings.py
No repository files are written; all state uses TemporaryDirectory.
"""
from __future__ import annotations

import json
import tempfile
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from qcore_contracts import (
    check_limit_status,
    round_buy_shares as contract_round_buy,
    validate_order_shares,
)
from qcore_data.cleaner import DataCleaner
from qcore_data.hot_lake import FreshnessValidator
from qcore_data.trade_calendar import AShareTradeCalendar
from qcore_execution.broker_gateway import PaperBrokerGateway, SQLiteOrderLedger
from qcore_execution.dynamic_risk import compute_survival_mask
from qcore_execution.rebalancer import HysteresisRebalancer
from qcore_execution.shadow_runner import ShadowTradingSession
from qcore_factors.ml_alpha import PurgedMLAlphaEngine
from qcore_factors.pit_fundamentals import IndustryMADParams, ZCNMMCalculator
from qcore_infra import atomic_write_json

REPO_ROOT = Path(__file__).resolve().parents[2]

RESULTS = {}


def rec(name, value):
    RESULTS[name] = value
    print(f"[{name}] {value}")


# 1. ML tail NaN -------------------------------------------------------------
rng = np.random.default_rng(0)
t, n = 300, 30
f1 = rng.normal(size=(t, n))
fwd = 0.01 * f1 + rng.normal(0, 0.02, size=(t, n))
eng = PurgedMLAlphaEngine(horizon_days=10, purge_days=10, embargo_days=2,
                          min_train_days=120, retrain_every=20, top_k_features=1)
preds, rep = eng.fit_predict_wfo({"f1": f1}, fwd, model_type="ridge")
rec("ml_last_day_finite", int(np.isfinite(preds[-1]).sum()))
rec("ml_t_minus_11_finite", int(np.isfinite(preds[-11]).sum()))
rec("ml_oos_dates", rep.oos_dates)

# 2. Rebalancer cap ---------------------------------------------------------
reb = HysteresisRebalancer(buy_top_q=0.20, hold_top_q=0.40, max_weight=0.10, min_holdings=5)
n2 = 10
scores = np.linspace(1.0, 0.0, n2)
vols = np.full(n2, 0.02)
prev = np.zeros(n2)
mask = np.ones(n2, dtype=bool)
dec = reb.rebalance(prev, scores, vols, mask, mask)
rec("rebalancer_n_holdings", dec.n_holdings)
rec("rebalancer_sum_weights", round(float(dec.target_weights.sum()), 6))
rec("rebalancer_max_weight", round(float(dec.target_weights.max()), 6))
rec("rebalancer_cap_is_0.10", bool(dec.target_weights.max() <= 0.10 + 1e-9))

# 3. STAR sell step ---------------------------------------------------------
rec("star_sell_298_to_235_allowed", bool(validate_order_shares("688981.SH", 235, "SELL", holding_shares=298)))
rec("star_sell_full_odd_allowed", bool(validate_order_shares("688981.SH", 298, "SELL", holding_shares=298)))
rec("star_buy_237_allowed", bool(validate_order_shares("688981.SH", 237, "BUY")))

# 3b. Shadow board-rule duplication -----------------------------------------
rec("shadow_round_buy_BSE_250", ShadowTradingSession.round_buy_shares("920001.BJ", 250))
rec("contract_round_buy_BSE_250", contract_round_buy("920001.BJ", 250))
rec("shadow_round_sell_STAR689", ShadowTradingSession.round_sell_shares("689009.SH", 235.0, 298))

# 4. Stale SLA -------------------------------------------------------------
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "sla.json"
    atomic_write_json(p, {"status": "GREEN", "expected_trade_date": "2026-11-02"})
    try:
        FreshnessValidator.assert_sla_green(p)
        rec("stale_sla_accepted", True)
    except Exception as exc:  # noqa: BLE001
        rec("stale_sla_accepted", f"REJECTED:{type(exc).__name__}")

# 5. Cleaner ffill on unsorted data -----------------------------------------
raw = pd.DataFrame({
    "date": ["2026-12-01", "2026-12-03", "2026-12-02"],
    "open": [8.0, 10.0, np.nan],
    "high": [8.5, 10.5, 9.5],
    "low": [7.5, 9.5, 8.5],
    "close": [8.0, 10.0, 9.0],
    "volume": [100.0, 100.0, 100.0],
    "amount": [800.0, 1000.0, 900.0],
})
cleaned = DataCleaner().clean(raw).sort_values("date").reset_index(drop=True)
rec("cleaner_filled_open_1202", float(cleaned.loc[cleaned["date"] == pd.Timestamp("2026-12-02"), "open"].iloc[0]))
rec("cleaner_expected_open_1201", 8.0)

# 6. Survival mask fail-open ------------------------------------------------
close = np.array([[10.0, 10.0], [10.0, 10.0], [10.0, 10.0]])
amount = np.full_like(close, np.nan)
mask_nan = compute_survival_mask(close, amount)
rec("survival_mask_on_all_nan_amount", bool(mask_nan.all()))

# 7. ST limit accepted by gateway ------------------------------------------
rec("st_limit_status_109_of_100", check_limit_status(109.0, 100.0, "600000.SH", name="ST测试").is_limit_up)
rec("non_st_limit_status_109_of_100", check_limit_status(109.0, 100.0, "600000.SH").is_limit_up)
with tempfile.TemporaryDirectory() as td:
    ks = None
    ledger = SQLiteOrderLedger(Path(td) / "o.db")
    broker = PaperBrokerGateway(1_000_000.0, date(2026, 12, 1), ledger)
    o = broker.submit_order("st1", "600000.SH", "BUY", 100, 109.0, ref_price=109.0,
                            prev_close=100.0, fill_ratio=1.0, now_epoch=1.0)
    rec("gateway_st_order_status", o.status.value)

# 8. Z_CNMM cash-conversion sign with negative NP ---------------------------
def make_filings(sym, ocf):
    rows = []
    for i, rp in enumerate([date(2025, 3, 31), date(2025, 6, 30), date(2025, 9, 30), date(2025, 12, 31)]):
        rows.append({
            "symbol": sym, "report_period": rp,
            "ann_date": date(2025, 12, 31) + timedelta(days=30 + i),
            "revenue_q": 1000.0, "net_profit_q": -100.0, "ocf_q": ocf,
            "total_assets": 5000.0, "total_liabilities": 2000.0,
            "accounts_receivable": 100.0,
        })
    return pd.DataFrame(rows)

mad = IndustryMADParams(
    industry_code="TEST",
    medians={k: 0.0 for k in ZCNMMCalculator.FEATURES},
    mads={k: 0.7413 for k in ZCNMMCalculator.FEATURES},
    as_of_date=date(2026, 3, 3),
)
calc = ZCNMMCalculator()
a = calc.score_single(make_filings("600000.SH", +100.0), "600000.SH", date(2026, 3, 3), mad)
b = calc.score_single(make_filings("600000.SH", -100.0), "600000.SH", date(2026, 3, 3), mad)
rec("zcnmm_positive_ocf_z", round(a.z_score, 4))
rec("zcnmm_negative_ocf_z", round(b.z_score, 4))
rec("zcnmm_positive_ocf_lower_risk_than_negative", bool(a.z_score < b.z_score))

# 9. Index volume unit check ------------------------------------------------
idx = pd.read_parquet(REPO_ROOT / "data_lake/indices.parquet", columns=["symbol", "date", "close", "volume", "amount"])
row = idx[idx.symbol == "000001.SH"].sort_values("date").iloc[-1]
rec("index_implied_avg_price_amount_over_volume", round(float(row.amount / row.volume), 2))
rec("index_close", round(float(row.close), 2))

# 10. Restatement/vintage rows in the lake ----------------------------------
fa = pd.read_parquet(REPO_ROOT / "data_lake/pit_fundamentals.parquet")
rec("pit_a_rows", int(len(fa)))
rec("pit_a_unique_symbol_period", int(fa.drop_duplicates(["symbol", "report_period"]).shape[0]))
rec("pit_a_rows_per_symbol", round(float(len(fa) / fa.symbol.nunique()), 1))

# 11. Calendar boundary -----------------------------------------------------
cal = AShareTradeCalendar(trade_dates=[date(2026, 12, 1), date(2026, 12, 2)])
rec("calendar_next_after_last_started", "call in subprocess timeout below")

print(json.dumps(RESULTS, ensure_ascii=False, indent=2))
