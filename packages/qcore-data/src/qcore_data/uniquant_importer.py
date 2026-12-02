"""UniQuant Data Lake & Financial Statement Importer for QuantCore (v3.0.1).

Bridges UniQuant's local Parquet lake (`gbbq.parquet` & Chinese 577-column financial wide tables)
into QuantCore's strict canonical schemas:
1. GBBQ normalization: maps `market` (`0 -> .SZ`, `1 -> .SH`, `2 -> .BJ`), filters `category == 1`
   (ex-rights/dividends only) to prevent share-structure rows from corrupting `adj_factor`.
2. Table A (`PITFinancialBridge`): maps Chinese columns (using `归属于母公司所有者的净利润`,
   never zero-filled `净利润`), drops rows with missing `ann_date` or `ann_date < report_period`,
   and converts cumulative YTD quarterly flows into strict single-quarter flows so `compute_ttm_flow`
   never double-counts.
3. Table B (`build_pit_cnmm_qar_panel`): maps all 13 verified ratio/quality columns, converts
   `ocf_to_np` from percentage (`%`) to ratio (`/ 100.0`) to match `[-5.0, 5.0]` clipping, preserves
   `0.0` on `gross_margin`/`ar_days` for financial-institution exemption, and computes
   `pit_effective_date = next_trading_day(ann_date)`.
"""
from __future__ import annotations

from datetime import date, timedelta
from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd

from qcore_contracts import DataContractError, TradeCalendarProtocol, to_canonical_symbol

GBBQ_MARKET_SUFFIX: Mapping[int, str] = {0: ".SZ", 1: ".SH", 2: ".BJ"}

TABLE_A_CHINESE_MAP: Mapping[str, str] = {
    "report_date": "report_period",
    "财报公告日期": "ann_date",
    "营业收入": "revenue_q",
    "归属于母公司所有者的净利润": "net_profit_q",
    "经营活动产生的现金流量净额": "ocf_q",
    "资产总计": "total_assets",
    "负债合计": "total_liabilities",
    "应收账款": "accounts_receivable",
    "归属于母公司股东权益(资产负债表)": "book_equity",
    "总股本": "total_shares",
}

TABLE_B_CHINESE_MAP: Mapping[str, str] = {
    "report_date": "report_period",
    "财报公告日期": "ann_date",
    "净资产收益率": "roe",
    "加权净资产收益率(每股指标)": "roe_deduct",
    "总资产报酬率": "roa",
    "销售毛利率(%)(非金融类指标)": "gross_margin",
    "经营活动产生的现金流量净额/营业收入": "ocf_to_rev",
    "经营活动现金净流量与净利润比率": "ocf_to_np",
    "净利润增长率(%)": "np_growth",
    "营业收入增长率(%)": "rev_growth",
    "资产负债率(%)": "debt_ratio",
    "应收帐款周转天数(非金融类指标)": "ar_days",
    "商誉": "goodwill",
    "归属于母公司股东权益(资产负债表)": "book_equity",
    "总资产周转率(非金融类指标)": "asset_turnover",
}


def _parse_yyyymmdd_series(series: pd.Series) -> pd.Series:
    """Parse int/float/str YYYYMMDD or ISO dates into `datetime.date` (NaT/invalid -> None)."""
    s = series.copy()
    out: list[date | None] = []
    for val in s:
        if pd.isna(val):
            out.append(None)
            continue
        if isinstance(val, pd.Timestamp):
            out.append(val.date())
            continue
        if isinstance(val, date):
            out.append(val)
            continue
        txt = str(val).strip()
        if txt.endswith(".0"):
            txt = txt[:-2]
        if len(txt) == 8 and txt.isdigit():
            try:
                out.append(date(int(txt[:4]), int(txt[4:6]), int(txt[6:8])))
                continue
            except ValueError:
                out.append(None)
                continue
        if len(txt) == 6 and txt.isdigit():
            # mootdx `财报公告日期` ships YYMMDD (e.g. 261024 = 2026-10-24).
            # The century boundary is unambiguous for A-share filings (19xx/20xx).
            yy = int(txt[:2])
            year = 2000 + yy if yy <= 69 else 1900 + yy
            try:
                out.append(date(year, int(txt[2:4]), int(txt[4:6])))
                continue
            except ValueError:
                out.append(None)
                continue
        parsed = pd.to_datetime(txt, errors="coerce")
        out.append(None if pd.isna(parsed) else parsed.date())
    return pd.Series(out, index=series.index, dtype="object")


def _next_trading_day(d: date, calendar: TradeCalendarProtocol | None = None) -> date:
    if calendar is not None:
        return calendar.next_trading_day(d)
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


class UniQuantImporter:
    """Contract-verified adapter converting UniQuant lake tables to QuantCore schemas."""

    @staticmethod
    def normalize_gbbq(
        gbbq_df: pd.DataFrame,
        *,
        require_category_1: bool = True,
        per_10_shares: bool = False,
    ) -> pd.DataFrame:
        """Convert UniQuant/TDX `gbbq.parquet` into `CorporateActionAdjuster` schema.

        Filters `category == 1` (ex-rights/dividends) by default and maps `market`
        `0 -> .SZ`, `1 -> .SH`, `2 -> .BJ`. Pass `per_10_shares=True` when consuming raw
        TDX/UniQuant `gbbq` rows (where `cash_div`, `split_ratio`, `rights_ratio` are
        quoted per 10 shares and must be divided by 10.0 to match per-share adjustment).
        """
        if gbbq_df is None or gbbq_df.empty:
            return pd.DataFrame(columns=["symbol", "date", "cash", "split", "rights", "r_price"])

        df = gbbq_df.copy()
        if require_category_1 and "category" in df.columns:
            df = df[pd.to_numeric(df["category"], errors="coerce") == 1].copy()
        if df.empty:
            return pd.DataFrame(columns=["symbol", "date", "cash", "split", "rights", "r_price"])

        if "symbol" not in df.columns:
            if "code" not in df.columns or "market" not in df.columns:
                raise DataContractError("GBBQ frame requires either 'symbol' or both ('code', 'market').")
            mkt_num = pd.to_numeric(df["market"], errors="coerce")
            suffix = mkt_num.map(GBBQ_MARKET_SUFFIX)
            if suffix.isna().any():
                unknown = sorted(set(df.loc[suffix.isna(), "market"].tolist()))
                raise DataContractError(f"Unsupported GBBQ market code(s): {unknown}")
            df["symbol"] = df["code"].astype(str).str.strip().str.zfill(6) + suffix
        df["symbol"] = df["symbol"].astype(str).map(to_canonical_symbol)

        df["date"] = _parse_yyyymmdd_series(df["date"])
        df = df[df["date"].notna()].copy()

        rename_map = {
            "cash_div": "cash",
            "split_ratio": "split",
            "rights_ratio": "rights",
            "rights_price": "r_price",
        }
        df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})
        for col in ("cash", "split", "rights", "r_price"):
            if col not in df.columns:
                df[col] = 0.0
            else:
                df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
        if per_10_shares:
            for col in ("cash", "split", "rights"):
                df[col] = df[col] / 10.0

        keep = ["symbol", "date", "cash", "split", "rights", "r_price"]
        return df[keep].sort_values(["symbol", "date"]).reset_index(drop=True)

    @staticmethod
    def merge_gbbq_lossless(
        existing: pd.DataFrame | None,
        incoming: pd.DataFrame | None,
        *,
        min_rows: int = 1,
    ) -> pd.DataFrame:
        """Losslessly merge two raw GBBQ frames, preserving ALL `category` values.

        `normalize_gbbq(require_category_1=True)` is the CONSUMER path for
        `CorporateActionAdjuster` (which only needs ex-rights/dividend events). This is the
        STORAGE path: it upserts raw rows on the composite key `(code, market, date, category)`
        so share-capital records (`category == 5`, ~113k rows = 67% of a real GBBQ) and every
        other category survive a metadata sync. Filtering to `category == 1` here would
        permanently destroy them (reference spec §3.6).

        Semantics:
        - Incoming rows UPDATE existing rows sharing the same composite key (fresh restatement wins).
        - Incoming rows with a NEW key are appended.
        - Existing rows absent from `incoming` are kept untouched.
        - Guard: raises if the merged row count would fall below `min_rows`, blocking a
          truncated/degenerate `incoming` from silently clobbering a full store.

        Returns the merged frame on the raw 8-column GBBQ contract
        `(code, market, date, category, cash_div, split_ratio, rights_ratio, rights_price)`.
        """
        cols = ["code", "market", "date", "category", "cash_div", "split_ratio", "rights_ratio", "rights_price"]
        key = ["code", "market", "date", "category"]

        def _norm(frame: pd.DataFrame | None) -> pd.DataFrame:
            if frame is None or frame.empty:
                return pd.DataFrame(columns=cols)
            out = frame.copy()
            for c in cols:
                if c not in out.columns:
                    out[c] = 0 if c == "category" else (0.0 if c not in ("code", "market", "date") else out.get(c))
            out["code"] = out["code"].astype(str).str.strip().str.zfill(6)
            out["market"] = pd.to_numeric(out["market"], errors="coerce").astype("Int64")
            out["date"] = pd.to_numeric(out["date"], errors="coerce").astype("Int64")
            out["category"] = pd.to_numeric(out["category"], errors="coerce").astype("Int64")
            for c in ("cash_div", "split_ratio", "rights_ratio", "rights_price"):
                out[c] = pd.to_numeric(out[c], errors="coerce").fillna(0.0)
            return out[cols].drop_duplicates(subset=key, keep="last")

        ex = _norm(existing)
        inc = _norm(incoming)

        n_existing = len(ex)
        if n_existing and len(inc) < min_rows:
            raise DataContractError(
                f"GBBQ lossless merge aborted: incoming has {len(inc)} rows < min_rows={min_rows} "
                f"(existing store holds {n_existing}); refusing to risk a truncated overwrite."
            )

        # Union of keys; existing rows not present in incoming are kept as-is.
        merged = pd.concat([ex, inc], ignore_index=True)
        merged = merged.drop_duplicates(subset=key, keep="last")  # incoming wins on key clash
        merged = merged.sort_values(key).reset_index(drop=True)

        # Data-loss guard: never return fewer rows than the existing store had.
        if n_existing and len(merged) < n_existing:
            raise DataContractError(
                f"GBBQ lossless merge aborted: merged {len(merged)} rows < existing {n_existing}; "
                f"this would destroy share-capital history."
            )
        return merged

    @staticmethod
    def ytd_to_single_quarter(
        df: pd.DataFrame,
        flow_cols: Sequence[str] = ("revenue_q", "net_profit_q", "ocf_q"),
    ) -> pd.DataFrame:
        """Convert cumulative YTD quarterly flow columns within each `(symbol, year)` to single-quarter flows.

        Rules (fail-closed):
        - Q1 (month == 3): `q_val = ytd_val`
        - Q2/Q3/Q4 (month in {6, 9, 12}): `q_val = ytd_val - prev_quarter_ytd` in the same fiscal year;
          if the immediately preceding quarter in the same fiscal year is missing, set NaN.
        """
        out = df.copy()
        present = [c for c in flow_cols if c in out.columns]
        if out.empty or not present:
            return out

        rp_dt = pd.to_datetime(out["report_period"])
        out["_yr"] = rp_dt.dt.year
        out["_mo"] = rp_dt.dt.month
        out = out.sort_values(["symbol", "_yr", "_mo"]).reset_index(drop=True)

        prev_mo_map = {6: 3, 9: 6, 12: 9}
        for col in present:
            ytd = pd.to_numeric(out[col], errors="coerce").to_numpy(dtype=np.float64)
            q_arr = np.full(len(out), np.nan, dtype=np.float64)
            for _, grp in out.groupby(["symbol", "_yr"], sort=False):
                idxs = grp.index.to_numpy()
                mos = grp["_mo"].to_numpy()
                mo_to_val: dict[int, float] = {}
                for row_i, mo in zip(idxs, mos, strict=True):
                    val = ytd[row_i]
                    if np.isfinite(val):
                        mo_to_val[int(mo)] = float(val)
                    if int(mo) == 3:
                        q_arr[row_i] = val
                    elif int(mo) in prev_mo_map:
                        prev_m = prev_mo_map[int(mo)]
                        if prev_m in mo_to_val and np.isfinite(val):
                            q_arr[row_i] = float(val) - mo_to_val[prev_m]
            out[col] = q_arr

        return out.drop(columns=["_yr", "_mo"])

    @classmethod
    def build_table_a_pit_fundamentals(
        cls,
        raw_fin_df: pd.DataFrame,
        *,
        symbol: str | None = None,
        is_ytd_cumulative: bool = True,
        impute_missing_ann_date: bool = False,
    ) -> pd.DataFrame:
        """Build QuantCore Table A (`PITFinancialBridge`) from UniQuant Chinese financial wide table.

        By default a filing with a missing `ann_date` is strictly dropped (no-lookahead).
        Set ``impute_missing_ann_date=True`` to instead impute it from the report period
        (annual +120d, interim +60d) — the reference-project convention — recovering
        filings that would otherwise be silently lost.
        """
        if raw_fin_df is None or raw_fin_df.empty:
            return pd.DataFrame(columns=["symbol", "report_period", "ann_date"])

        df = raw_fin_df.copy()
        if "symbol" not in df.columns:
            if symbol is not None:
                df["symbol"] = to_canonical_symbol(symbol, asset_type="stock")
            elif "code" in df.columns:
                df["symbol"] = df["code"].astype(str).map(lambda c: to_canonical_symbol(c, asset_type="stock"))
            else:
                raise DataContractError("Financial frame requires 'symbol', 'code', or explicit `symbol` argument.")
        else:
            df["symbol"] = df["symbol"].astype(str).map(lambda c: to_canonical_symbol(c, asset_type="stock"))

        # In TDX gpcw*.dat, `其中：营业收入` is YTD cumulative (matching YTD net profit / OCF),
        # whereas the first `营业收入` column (col 230) is already single-quarter. Prefer YTD
        # `其中：营业收入` when `is_ytd_cumulative=True` so ytd_to_single_quarter never subtracts
        # YTD Q2 from single-quarter Q3.
        if is_ytd_cumulative and "其中：营业收入" in df.columns and "revenue_q" not in df.columns:
            df["revenue_q"] = df["其中：营业收入"]

        ren = {src: dst for src, dst in TABLE_A_CHINESE_MAP.items() if src in df.columns and dst not in df.columns}
        df = df.rename(columns=ren)

        for req in ("report_period", "ann_date"):
            if req not in df.columns:
                # With imputation enabled a wholly-absent ann_date column is recoverable
                # (it becomes all-NaN, then filled from report_period), so don't hard-fail.
                if req == "ann_date" and impute_missing_ann_date:
                    df["ann_date"] = pd.NaT
                    continue
                raise DataContractError(f"UniQuant financial frame missing required column mapped to '{req}'.")

        df["report_period"] = _parse_yyyymmdd_series(df["report_period"])
        df["ann_date"] = _parse_yyyymmdd_series(df["ann_date"])
        if impute_missing_ann_date:
            # Reference-project fallback (UniQuant/Wyckoff): impute a MISSING announcement
            # date from the report period — annual (Dec) +120d, interim (Q1/H1/Q3) +60d.
            # Only fills NaN; a real ann_date is never overridden. Imputed dates are
            # strictly after report_period, so the no-lookahead invariant still holds.
            def _impute(row_ann: date | None, row_rp: date | None) -> date | None:
                if not pd.isna(row_ann):
                    return row_ann
                if row_rp is None or pd.isna(row_rp):
                    return None
                delta = timedelta(days=120) if row_rp.month == 12 else timedelta(days=60)
                return row_rp + delta

            df["ann_date"] = [_impute(a, r) for a, r in zip(df["ann_date"], df["report_period"], strict=True)]
        # Strict PIT hygiene: drop missing ann_date or impossible ann_date < report_period
        df = df[df["report_period"].notna() & df["ann_date"].notna()].copy()
        df = df[df["ann_date"] >= df["report_period"]].copy()

        keep_cols = ["symbol", "report_period", "ann_date"] + [
            c
            for c in (
                "revenue_q",
                "net_profit_q",
                "ocf_q",
                "total_assets",
                "total_liabilities",
                "accounts_receivable",
                "book_equity",
                "total_shares",
            )
            if c in df.columns
        ]
        df = df[keep_cols].drop_duplicates(subset=["symbol", "report_period"], keep="last").reset_index(drop=True)
        for c in keep_cols[3:]:
            df[c] = pd.to_numeric(df[c], errors="coerce")

        if is_ytd_cumulative:
            df = cls.ytd_to_single_quarter(df, flow_cols=("revenue_q", "net_profit_q", "ocf_q"))

        return df.sort_values(["symbol", "report_period"]).reset_index(drop=True)

    @staticmethod
    def build_table_b_cnmm_qar(
        raw_fin_df: pd.DataFrame,
        *,
        symbol: str | None = None,
        calendar: TradeCalendarProtocol | None = None,
        ocf_to_np_in_percent: bool = True,
    ) -> pd.DataFrame:
        """Build QuantCore Table B (`build_pit_cnmm_qar_panel`) with exact unit normalization & PIT effective dates.

        Key guards:
        - Converts `ocf_to_np` from percentage (`%`, e.g. `125.71`) to ratio (`1.2571`) when
          `ocf_to_np_in_percent=True`, matching `pit_cnmm_qar.py`'s `[-5.0, 5.0]` clip bounds.
        - Computes `pit_effective_date = next_trading_day(ann_date)` strictly causal.
        - Falls back `roe_deduct` to `roe` when `roe_deduct` is absent or NaN.
        - Preserves `0.0` on `gross_margin` and `ar_days` so financial-institution exemption triggers.
        """
        if raw_fin_df is None or raw_fin_df.empty:
            return pd.DataFrame(columns=["symbol", "report_period", "pit_effective_date", "roe"])

        df = raw_fin_df.copy()
        if "symbol" not in df.columns:
            if symbol is not None:
                df["symbol"] = to_canonical_symbol(symbol, asset_type="stock")
            elif "code" in df.columns:
                df["symbol"] = df["code"].astype(str).map(lambda c: to_canonical_symbol(c, asset_type="stock"))
            else:
                raise DataContractError("Financial frame requires 'symbol', 'code', or explicit `symbol` argument.")
        else:
            df["symbol"] = df["symbol"].astype(str).map(lambda c: to_canonical_symbol(c, asset_type="stock"))

        ren = {src: dst for src, dst in TABLE_B_CHINESE_MAP.items() if src in df.columns and dst not in df.columns}
        df = df.rename(columns=ren)

        for req in ("report_period", "ann_date", "roe"):
            if req not in df.columns:
                raise DataContractError(f"UniQuant Table B frame missing required column mapped to '{req}'.")

        df["report_period"] = _parse_yyyymmdd_series(df["report_period"])
        df["ann_date"] = _parse_yyyymmdd_series(df["ann_date"])
        df = df[df["report_period"].notna() & df["ann_date"].notna()].copy()
        df = df[df["ann_date"] >= df["report_period"]].copy()
        df["pit_effective_date"] = df["ann_date"].map(lambda d: _next_trading_day(d, calendar))

        metric_cols = [
            "roe",
            "roe_deduct",
            "roa",
            "gross_margin",
            "ocf_to_rev",
            "ocf_to_np",
            "np_growth",
            "rev_growth",
            "debt_ratio",
            "ar_days",
            "goodwill",
            "book_equity",
            "asset_turnover",
        ]
        present_metrics = [c for c in metric_cols if c in df.columns]
        for c in present_metrics:
            df[c] = pd.to_numeric(df[c], errors="coerce")

        if "roe_deduct" in df.columns:
            df["roe_deduct"] = df["roe_deduct"].combine_first(df["roe"])

        if ocf_to_np_in_percent and "ocf_to_np" in df.columns:
            df["ocf_to_np"] = df["ocf_to_np"] / 100.0

        keep = ["symbol", "report_period", "ann_date", "pit_effective_date"] + present_metrics
        return (
            df[keep]
            .drop_duplicates(subset=["symbol", "report_period"], keep="last")
            .sort_values(["symbol", "report_period"])
            .reset_index(drop=True)
        )
