"""Hermetic tests for the mootdx quarterly-financial download channel.

`mootdx` is an optional [live] dependency and is NOT imported at module load; the network
(`fetch`) and parser (`parse`) are injectable, so these tests run without mootdx installed
and without network access.
"""
from __future__ import annotations

import hashlib
import zipfile
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from qcore_data import UniQuantImporter, fetch_quarterly_financials, incremental_update_financial_lake
from qcore_data.mootdx_financial import (
    download_gpcw_zip,
    extract_gpcw_dat,
    parse_gpcw_dat,
    select_gpcw_entries,
)

REAL = "gpcw20260930.zip"
PLACEHOLDER = "gpcw20261231.zip"
REPORT_DATE = 20260930


def _entry(filename: str, size: int) -> dict:
    return {"filename": filename, "filesize": size, "hash": ""}


def _fake_index() -> list:
    return [
        _entry(PLACEHOLDER, 164),  # future-period shell -> filtered out
        _entry(REAL, 5_494_837),  # real archive
        "not-a-dict",  # index noise -> filtered out
        {"filename": "something.txt", "filesize": 999_999},  # non-gpcw -> filtered out
    ]


# ------------------------------------------------------------------ select
def test_select_filters_placeholders_and_noise():
    picked = select_gpcw_entries(_fake_index())
    assert [e["filename"] for e in picked] == [REAL]


def test_select_latest_n():
    idx = [
        _entry("gpcw20260930.zip", 5_000_000),
        _entry("gpcw20260630.zip", 5_000_000),
        _entry("gpcw20260331.zip", 5_000_000),
    ]
    picked = select_gpcw_entries(idx, latest=2)
    # newest first
    assert [e["filename"] for e in picked] == ["gpcw20260930.zip", "gpcw20260630.zip"]


# ------------------------------------------------------------------ download + md5
def test_download_md5_mismatch_raises(tmp_path):
    entry = {"filename": REAL, "filesize": 100, "hash": "deadbeef"}
    # fetch writes bytes that do NOT match the declared hash
    with pytest.raises(ValueError, match="MD5 mismatch"):
        download_gpcw_zip(entry, tmp_path, fetch=lambda d, fn: (d / fn).write_bytes(b"nope"))


def test_download_cache_hit_skips_fetch(tmp_path):
    zip_path = tmp_path / REAL
    zip_path.write_bytes(b"cached")
    called = []

    def _fetch(d, fn):  # pragma: no cover - must not be called on cache hit
        called.append(fn)

    out = download_gpcw_zip({"filename": REAL, "filesize": 6, "hash": ""}, tmp_path, fetch=_fetch)
    assert out == zip_path
    assert called == []  # fetch skipped


# ------------------------------------------------------------------ extract
def test_extract_pulls_inner_dat(tmp_path):
    dat_name = "gpcw20260930.dat"
    zip_path = tmp_path / REAL
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(dat_name, b"binary-financial-payload")
    staging = tmp_path / "staging"
    out = extract_gpcw_dat(zip_path, staging)
    assert out == staging / dat_name
    assert out.exists()


def test_extract_no_dat_raises(tmp_path):
    zip_path = tmp_path / REAL
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("readme.txt", "no dat here")
    with pytest.raises(ValueError, match="no gpcw"):
        extract_gpcw_dat(zip_path, tmp_path / "staging")


# ------------------------------------------------------------------ parse
def test_parse_dedupes_duplicate_columns(tmp_path):
    dat = tmp_path / "gpcw20260930.dat"
    dat.write_bytes(b"x")

    def _fake_parse(_path: str) -> pd.DataFrame:
        # mootdx emits duplicate column names (e.g. repeated 占位 cols)
        df = pd.DataFrame([[1, 2, 3]], columns=["code", "资产总计", "资产总计"])
        return df

    out = parse_gpcw_dat(dat, parse=_fake_parse)
    assert list(out.columns) == ["code", "资产总计"]  # duplicate dropped


# ------------------------------------------------------------------ orchestration + importer
def _write_real_zip(cache_dir: Path) -> dict:
    """Build a real zip on disk and return an index entry with a matching md5.

    The payload is padded above MIN_REAL_ZIP_BYTES so select_gpcw_entries() treats it as a
    real archive (a real quarterly .dat is MB-scale; a placeholder shell is ~164 bytes).
    """
    dat_name = "gpcw20260930.dat"
    staging = cache_dir / "_build"
    staging.mkdir(parents=True, exist_ok=True)
    dat_path = staging / dat_name
    dat_path.write_bytes(b"payload" + b"\0" * 20_000)  # > MIN_REAL_ZIP_BYTES once zipped
    zip_path = cache_dir / REAL
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.write(dat_path, dat_name)
    digest = hashlib.md5(zip_path.read_bytes()).hexdigest()
    return {"filename": REAL, "filesize": zip_path.stat().st_size, "hash": digest}


def test_fetch_quarterly_financials_orchestration(tmp_path):
    cache_dir = tmp_path / "cache"
    staging = tmp_path / "staging"
    entry = _write_real_zip(cache_dir)
    seen: list[str] = []

    def _fetch(d: Path, fn: str) -> None:
        seen.append(fn)  # file already on disk from _write_real_zip; fetch is a no-op

    def _parse(path: str) -> pd.DataFrame:
        return pd.DataFrame(
            [[ "000001", REPORT_DATE, 261024.0, 1.0e8, 1.0e10]],
            columns=["code", "report_date", "财报公告日期", "归属于母公司所有者的净利润", "资产总计"],
        )

    df = fetch_quarterly_financials(
        cache_dir, staging, latest=1, index=[entry], fetch=_fetch, parse=_parse
    )
    assert df.shape[0] == 1
    assert "资产总计" in df.columns


def test_multiperiod_concat_preserves_code_column(tmp_path):
    """Multi-period pulls must keep the stock `code`, which `FinancialReader.to_data` returns as the INDEX.

    Regression: `pd.concat(..., ignore_index=True)` used to discard the `code` index, leaving
    multi-period frames with a RangeIndex and no code — so `UniQuantImporter.build_table_a/b`
    could not map rows back to symbols. The fix promotes `code` to a column before concat.
    """
    cache_dir = tmp_path / "cache"
    staging = tmp_path / "staging"

    def _zip(filename: str) -> dict:
        dat_name = filename.replace(".zip", ".dat")
        build = cache_dir / "_build"
        build.mkdir(parents=True, exist_ok=True)
        dat_path = build / dat_name
        dat_path.write_bytes(b"payload" + b"\0" * 20_000)
        zp = cache_dir / filename
        with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.write(dat_path, dat_name)
        return {"filename": filename, "filesize": zp.stat().st_size, "hash": hashlib.md5(zp.read_bytes()).hexdigest()}

    entries = [_zip("gpcw20260630.zip"), _zip(REAL)]

    def _parse(path: str) -> pd.DataFrame:
        # Mirror mootdx: code is the INDEX (not a column), one row per stock per period.
        # ann_date (财报公告日期, YYMMDD) must be a valid date >= report_period for the importer.
        if path.endswith("gpcw20260930.dat"):
            period, ann = REPORT_DATE, 261024  # 2026-09-30 filed 2026-10-24
        else:
            period, ann = 20260630, 260815  # 2026-06-30 filed 2026-08-15
        return pd.DataFrame(
            [[1.0e8, 1.0e10, ann]],
            index=pd.Index(["000001"], name="code"),
            columns=["资产总计", "归属于母公司所有者的净利润", "财报公告日期"],
        ).assign(report_date=period)

    df = fetch_quarterly_financials(
        cache_dir, staging, latest=2, index=entries, fetch=lambda d, fn: None, parse=_parse
    )
    assert len(df) == 2  # 2 periods x 1 stock
    assert "code" in df.columns  # <-- the regression: code survived concat
    assert set(df["code"]) == {"000001"}
    # and it still flows into the importer without an explicit symbol
    table_a = UniQuantImporter.build_table_a_pit_fundamentals(df)
    assert set(table_a["symbol"]) == {"000001.SZ"}


def test_fetched_frame_feeds_uniquant_table_a(tmp_path):
    """The downloaded wide frame must flow straight into UniQuantImporter (self-sufficient)."""
    cache_dir = tmp_path / "cache"
    staging = tmp_path / "staging"
    entry = _write_real_zip(cache_dir)

    def _parse(path: str) -> pd.DataFrame:
        return pd.DataFrame(
            [[ "000001", REPORT_DATE, 261024.0, 1.0e8, 1.0e10, 1.0e9]],
            columns=["code", "report_date", "财报公告日期", "归属于母公司所有者的净利润", "资产总计", "总股本"],
        )

    df = fetch_quarterly_financials(
        cache_dir, staging, latest=1, index=[entry], fetch=lambda d, fn: None, parse=_parse
    )
    table_a = UniQuantImporter.build_table_a_pit_fundamentals(df, symbol="000001.SZ")
    assert len(table_a) == 1
    assert table_a["report_period"].iloc[0] == date(2026, 9, 30)
    assert table_a["ann_date"].iloc[0] == date(2026, 10, 24)  # YYMMDD parsed


def test_download_stale_cache_refetches_on_hash_change(tmp_path):
    """When server updates an in-season gpcw*.zip hash, stale local cache must refetch."""
    zip_path = tmp_path / REAL
    zip_path.write_bytes(b"stale-yesterday-payload")
    new_payload = b"fresh-today-payload"
    new_hash = hashlib.md5(new_payload).hexdigest()
    fetched = []

    def _fetch(d: Path, fn: str) -> None:
        fetched.append(fn)
        (d / fn).write_bytes(new_payload)

    out = download_gpcw_zip({"filename": REAL, "filesize": len(new_payload), "hash": new_hash}, tmp_path, fetch=_fetch)
    assert out == zip_path
    assert fetched == [REAL]
    assert zip_path.read_bytes() == new_payload


def test_incremental_update_financial_lake_merges_and_noop(tmp_path):
    """Merging new quarter preserves YTD prior quarters for single-quarter math and skips no-op reruns."""
    lake_dir = tmp_path / "lake"
    q1 = pd.DataFrame(
        [
            {
                "code": "600519",
                "report_date": 20260331,
                "财报公告日期": 20260429,
                "营业收入": 500.0,
                "其中：营业收入": 500.0,
                "归属于母公司所有者的净利润": 250.0,
                "经营活动产生的现金流量净额": 180.0,
                "净资产收益率": 8.0,
            }
        ]
    )
    m1 = incremental_update_financial_lake(q1, lake_dir)
    assert m1["updated"] is True
    assert m1["table_a_rows"] == 1
    assert (lake_dir / "pit_fundamentals.parquet").exists()
    assert (lake_dir / "pit_cnmm_qar.parquet").exists()

    # Exact duplicate rerun must be NO_OP_UNCHANGED
    m_noop = incremental_update_financial_lake(q1, lake_dir)
    assert m_noop["status"] == "NO_OP_UNCHANGED"
    assert m_noop["updated"] is False

    # Incoming Q2 YTD merges against stored Q1 to produce Q2 single-quarter flow = 400 / 200
    q2 = pd.DataFrame(
        [
            {
                "code": "600519",
                "report_date": 20260630,
                "财报公告日期": 20260820,
                "营业收入": 400.0,
                "其中：营业收入": 900.0,
                "归属于母公司所有者的净利润": 450.0,
                "经营活动产生的现金流量净额": 380.0,
                "净资产收益率": 15.0,
            }
        ]
    )
    m2 = incremental_update_financial_lake(q2, lake_dir)
    assert m2["updated"] is True
    assert m2["raw_rows"] == 2
    tbl_a = pd.read_parquet(lake_dir / "pit_fundamentals.parquet").sort_values("report_period")
    assert list(tbl_a["revenue_q"]) == [500.0, 400.0]
    assert list(tbl_a["net_profit_q"]) == [250.0, 200.0]
