"""Unit tests for the ea82734+ fixes: symbol universe (BJ), YYMMDD parsing,
authoritative trade calendar, and PIT missing-ann_date imputation.

These close the "new branches not unit-covered" gap flagged in review.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd
import pytest

from qcore_data import UniQuantImporter
from qcore_data.trade_calendar import AShareTradeCalendar, load_trade_calendar
from qcore_data.uniquant_importer import _parse_yyyymmdd_series

FIXTURES = Path(__file__).parent / "fixtures"


# --------------------------------------------------------------------------- B1: symbol universe
def _load_universe_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "syncmod_under_test", Path(__file__).parent.parent / "scripts" / "sync_a_share_5200_tdxdata.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_build_symbol_universe_covers_all_three_exchanges():
    mod = _load_universe_module()
    syms = mod.build_symbol_universe(["600519", "000001", "920001", "830799", "430047", "300750", "688981"])
    assert "600519.SH" in syms
    assert "000001.SZ" in syms
    assert "300750.SZ" in syms
    assert "688981.SH" in syms
    # Beijing prefixes 43/83/87/88/920 all map to .BJ
    assert "920001.BJ" in syms
    assert "830799.BJ" in syms
    assert "430047.BJ" in syms


def test_build_symbol_universe_from_real_fixture_includes_beijing():
    mod = _load_universe_module()
    codes = json.loads((FIXTURES / "a_share_codes.json").read_text())
    syms = mod.build_symbol_universe(codes)
    bj = [s for s in syms if s.endswith(".BJ")]
    assert len(bj) > 300, f"expected real Beijing coverage, got {len(bj)}"
    assert mod.classify_tier("920001.BJ", set()) == "tier4_beijing"


# --------------------------------------------------------------------------- B2a: YYMMDD parsing
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("20261024", date(2026, 10, 24)),  # YYYYMMDD unchanged
        ("20261024.0", date(2026, 10, 24)),
        ("261024", date(2026, 10, 24)),  # YYMMDD (mootdx)
        ("261024.0", date(2026, 10, 24)),
        ("991231", date(1999, 12, 31)),  # century boundary -> 19xx
        ("000101", date(2000, 1, 1)),  # century boundary -> 20xx
        ("20261301", None),  # invalid month -> fail closed
        ("000000", None),
        ("202610", None),  # ambiguous 6-digit, invalid as YYMMDD
        ("", None),
        ("notadate", None),
    ],
)
def test_parse_yyyymmdd_series(raw, expected):
    out = _parse_yyyymmdd_series(pd.Series([raw])).iloc[0]
    assert out == expected


def test_mootdx_ann_date_survives_table_b():
    # A mootdx-style row (YYMMDD ann_date) must not be dropped by PIT hygiene now.
    raw = pd.DataFrame(
        [
            {
                "code": "000001",
                "report_date": 20260930,
                "财报公告日期": 261024.0,  # YYMMDD float
                "净资产收益率": 7.04,
            }
        ]
    )
    b = UniQuantImporter.build_table_b_cnmm_qar(raw, symbol="000001.SZ")
    assert len(b) == 1
    assert b["ann_date"].iloc[0] == date(2026, 10, 24)


# --------------------------------------------------------------------------- B2b: trade calendar
def test_calendar_explicit_trade_dates_takes_precedence():
    days = [date(2026, 1, 1), date(2026, 1, 5), date(2026, 1, 6)]
    cal = AShareTradeCalendar(trade_dates=days)
    # 2026-01-02 (Fri) is NOT in the authoritative set -> not a trading day,
    # even though the weekend-rule fallback would call it one.
    assert cal.is_trading_day(date(2026, 1, 2)) is False
    assert cal.is_trading_day(date(2026, 1, 5)) is True
    assert cal.next_trading_day(date(2026, 1, 1)) == date(2026, 1, 5)


def test_calendar_default_mode_weekend_rule():
    cal = AShareTradeCalendar()
    # Sat/Sun not trading; a weekday not in holiday set is trading.
    assert cal.is_trading_day(date(2026, 1, 3)) is False  # Sat
    assert cal.is_trading_day(date(2026, 1, 2)) is False  # Fri, but a hardcoded holiday
    assert cal.is_trading_day(date(2026, 3, 6)) is True  # Fri, not a holiday


def test_load_trade_calendar_csv_fallback(tmp_path):
    csv = tmp_path / "trade_calendar.csv"
    csv.write_text(
        "trade_date\n2026-01-05\n2026-01-06\n2026-01-07\n",
        encoding="utf-8-sig",
    )
    # Network disabled -> must fall back to the CSV (no AkShare call).
    cal = load_trade_calendar(csv_path=csv, prefer_network=False)
    assert cal.is_trading_day(date(2026, 1, 6)) is True
    assert cal.is_trading_day(date(2026, 1, 8)) is False  # not in set


def test_load_trade_calendar_network_preferred_over_csv(tmp_path):
    csv = tmp_path / "trade_calendar.csv"
    csv.write_text("trade_date\n2026-01-05\n", encoding="utf-8-sig")
    fake = pd.DataFrame({"trade_date": ["2026-02-10", "2026-02-11"]})
    with mock.patch("akshare.calendar_trade_date_hist_sina", return_value=fake, create=True):
        cal = load_trade_calendar(csv_path=csv, prefer_network=True)
    assert cal.is_trading_day(date(2026, 2, 10)) is True
    assert cal.is_trading_day(date(2026, 1, 5)) is False  # CSV ignored when network wins


def test_load_trade_calendar_hardcoded_fallback(tmp_path):
    # No network, no CSV -> default holiday calendar, still functional.
    cal = load_trade_calendar(csv_path=tmp_path / "missing.csv", prefer_network=False)
    assert cal.is_trading_day(date(2026, 3, 6)) is True
    assert cal.is_trading_day(date(2026, 10, 1)) is False  # National Day holiday


# --------------------------------------------------------------------------- B2c: PIT imputation
def _table_a_row(report_period, ann_date):
    row = {
        "symbol": "000001.SZ",
        "report_period": report_period,
        "归属于母公司所有者的净利润": 1.0e8,
        "资产总计": 1.0e10,
        "总股本": 1.0e9,
    }
    if ann_date is not None:
        row["财报公告日期"] = ann_date
    return row


def test_pit_imputation_recovers_missing_ann_date():
    # Annual report (Dec) missing ann_date -> imputed +120d.
    raw = pd.DataFrame([_table_a_row(20251231, None)])
    # Default strict mode: absent ann_date column is a hard contract error.
    from qcore_contracts import DataContractError

    with pytest.raises(DataContractError):
        UniQuantImporter.build_table_a_pit_fundamentals(raw, symbol="000001.SZ")

    imputed = UniQuantImporter.build_table_a_pit_fundamentals(
        raw, symbol="000001.SZ", impute_missing_ann_date=True
    )
    assert len(imputed) == 1
    assert imputed["ann_date"].iloc[0] == date(2026, 4, 30)  # 2025-12-31 + 120d


def test_pit_strict_mode_drops_nan_ann_date():
    # When the ann_date column EXISTS but the value is NaN, strict mode drops the row.
    raw = pd.DataFrame([{**_table_a_row(20251231, None), "财报公告日期": None}])
    out = UniQuantImporter.build_table_a_pit_fundamentals(raw, symbol="000001.SZ")
    assert len(out) == 0


def test_pit_imputation_interim_uses_60d():
    raw = pd.DataFrame([_table_a_row(20260331, None)])
    imputed = UniQuantImporter.build_table_a_pit_fundamentals(
        raw, symbol="000001.SZ", impute_missing_ann_date=True
    )
    assert imputed["ann_date"].iloc[0] == date(2026, 5, 30)  # 2026-03-31 + 60d


def test_pit_imputation_never_overrides_real_ann_date():
    raw = pd.DataFrame([_table_a_row(20251231, 20260315)])  # real ann_date present
    imputed = UniQuantImporter.build_table_a_pit_fundamentals(
        raw, symbol="000001.SZ", impute_missing_ann_date=True
    )
    assert imputed["ann_date"].iloc[0] == date(2026, 3, 15)  # untouched


def test_pit_imputation_still_drops_impossible_dates():
    # ann_date BEFORE report_period is impossible -> dropped even with imputation on.
    raw = pd.DataFrame([_table_a_row(20251231, 20250101)])
    out = UniQuantImporter.build_table_a_pit_fundamentals(
        raw, symbol="000001.SZ", impute_missing_ann_date=True
    )
    assert len(out) == 0


def test_sync_universe_skips_non_trading_day_cleanly(tmp_path):
    mod = _load_universe_module()
    cal_csv = tmp_path / "trade_calendar.csv"
    cal_csv.write_text("trade_date\n2026-09-30\n2026-10-09\n", encoding="utf-8-sig")

    with (
        mock.patch.object(mod, "load_trade_calendar", return_value=AShareTradeCalendar(trade_dates=[date(2026, 9, 30), date(2026, 10, 9)])),
        mock.patch.object(mod, "HAConnectionPool") as mock_pool,
    ):
        rc = mod.sync_universe(
            lake_dir=tmp_path,
            mode="daily",
            start_date=date(2004, 1, 1),
            end_date=date(2026, 10, 1),  # National Day holiday
            skip_non_trading=True,
        )
    assert rc == 0
    mock_pool.assert_not_called()
    assert not (tmp_path / "pre_market_sla.json").exists()


def test_compute_incremental_fetch_start_narrows_lookback(tmp_path):
    mod = _load_universe_module()
    floor_d = date(2004, 1, 1)
    # Without hot lake -> default 15d lookback
    assert mod._compute_incremental_fetch_start(tmp_path, date(2026, 12, 3), floor_d) == date(2026, 11, 18)

    # With hot lake already at 2026-12-02 -> tightens to 2026-11-29 (3-day overlap)
    pd.DataFrame({"date": [pd.Timestamp("2026-12-02")], "symbol": ["600519.SH"]}).to_parquet(
        tmp_path / "hot_eod_300d.parquet", index=False
    )
    assert mod._compute_incremental_fetch_start(tmp_path, date(2026, 12, 3), floor_d) == date(2026, 11, 29)


def test_sync_universe_financials_only_updates_pit_lake(tmp_path):
    mod = _load_universe_module()
    fake_fin = pd.DataFrame(
        [
            {
                "code": "600519",
                "report_date": 20260930,
                "财报公告日期": 20261031,
                "营业收入": 400.0,
                "其中：营业收入": 1300.0,
                "归属于母公司所有者的净利润": 640.0,
                "净资产收益率": 24.0,
            }
        ]
    )
    with (
        mock.patch.object(mod, "load_trade_calendar", return_value=AShareTradeCalendar()),
        mock.patch.object(mod, "fetch_quarterly_financials", return_value=fake_fin) as mock_fetch,
        mock.patch.object(mod, "HAConnectionPool") as mock_pool,
    ):
        rc = mod.sync_universe(
            lake_dir=tmp_path,
            mode="daily",
            start_date=date(2004, 1, 1),
            end_date=date(2026, 12, 2),
            financials_only=True,
            financials_latest=2,
        )
    assert rc == 0
    mock_fetch.assert_called_once()
    mock_pool.assert_not_called()
    assert (tmp_path / "pit_fundamentals.parquet").exists()
    assert (tmp_path / "pit_cnmm_qar.parquet").exists()


def test_import_uniquant_base_skip_delisted_preserves_existing(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "import_uq_under_test", Path(__file__).parent.parent / "scripts" / "import_uniquant_base.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    uq = tmp_path / "uq"
    lake = tmp_path / "lake"
    (uq / "data" / "lake" / "quotes" / "daily").mkdir(parents=True)
    (uq / "data" / "lake" / "quotes" / "index").mkdir(parents=True)
    (uq / "data" / "fq").mkdir(parents=True)
    lake.mkdir(parents=True)

    # Corrupted UniQuant delisted file must not overwrite clean existing delisted.parquet when skip_delisted=True
    pd.DataFrame([{"date": "2020-01-06", "open": 0.1, "high": 0.1, "low": 0.1, "close": 0.1, "volume": 100.0, "amount": 10.0}]).to_parquet(
        uq / "data" / "lake" / "quotes" / "daily" / "000018.SZ.parquet", index=False
    )
    pd.DataFrame([{"date": "2026-12-02", "open": 3000.0, "high": 3010.0, "low": 2990.0, "close": 3005.0, "volume": 1000.0, "amount": 3e6}]).to_parquet(
        uq / "data" / "lake" / "quotes" / "index" / "000001.SH.parquet", index=False
    )
    pd.DataFrame(
        [{"code": "600519", "market": 1, "date": 20260626, "category": 1, "cash_div": 5.0, "split_ratio": 0.0, "rights_ratio": 0.0, "rights_price": 0.0}]
    ).to_parquet(uq / "data" / "fq" / "gbbq.parquet", index=False)

    sentinel = pd.DataFrame([{"date": pd.Timestamp("2020-01-06"), "open": 0.27, "high": 0.27, "low": 0.27, "close": 0.27, "volume": 500.0, "amount": 135.0, "symbol": "000018.SZ"}])
    sentinel.to_parquet(lake / "delisted.parquet", index=False)

    manifest = mod.import_uniquant_base(uq, lake, skip_delisted=True)
    assert manifest["delisted_skipped"] is True
    preserved = pd.read_parquet(lake / "delisted.parquet")
    assert float(preserved["close"].iloc[0]) == pytest.approx(0.27)
    assert (lake / "indices.parquet").exists()
    assert (lake / "gbbq.parquet").exists()
