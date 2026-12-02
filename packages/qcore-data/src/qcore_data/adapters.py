"""Dual-Source Market Data Adapters (TDX TCP + AkShare HTTPS failover).

Enforces QuantCore Day-1 invariants:
- Canonical symbol keys (`002216.SZ`, `600519.SH`, `920001.BJ`).
- `volume` in SHARES, `amount` in CNY, `adj_type = raw`.
- Explicit `failed_symbols` reporting via `BatchFetchResult` (never silently drops failures).
"""

from __future__ import annotations

from datetime import date
from collections.abc import Sequence

import pandas as pd

from qcore_contracts import BatchFetchResult, market_code_int, to_canonical_symbol

from .cleaner import DataCleaner
from .validator import DataValidator


def _to_prefix_symbol(canon_symbol: str) -> str:
    code6, _, exch = canon_symbol.partition(".")
    return f"{exch.lower()}{code6}"


class AkShareLiveAdapter:
    """HTTPS market data adapter backed by AkShare Tencent daily bars (`volume=shares`, `amount=CNY`)."""

    def __init__(self) -> None:
        self._cleaner = DataCleaner()
        self._validator = DataValidator()

    def fetch_daily_raw(self, symbol: str, start_date: date, end_date: date) -> pd.DataFrame:
        import akshare as ak  # Lazy optional dependency

        canon = to_canonical_symbol(symbol)
        tx_sym = _to_prefix_symbol(canon)
        raw = ak.stock_zh_a_hist_tx(
            symbol=tx_sym,
            start_date=start_date.strftime("%Y%m%d"),
            end_date=end_date.strftime("%Y%m%d"),
            adjust="",
        )
        if raw is None or raw.empty:
            return pd.DataFrame()
        df = raw[["date", "open", "high", "low", "close", "volume", "amount"]].copy()
        df["date"] = pd.to_datetime(df["date"])
        df["symbol"] = canon
        cleaned = self._cleaner.clean(df)
        if not self._validator.validate(cleaned, require_adjusted=False):
            raise ValueError(f"AkShareLiveAdapter validation failed for {canon}")
        return cleaned


class TdxTcpAdapter:
    """Tongdaxin TCP 7709 adapter with multi-host failover (for local/unrestricted network)."""

    def __init__(self, timeout_sec: float = 2.0, max_hosts: int = 8) -> None:
        self.timeout_sec = float(timeout_sec)
        self.max_hosts = int(max_hosts)
        self._cleaner = DataCleaner()
        self._validator = DataValidator()

    def fetch_daily_raw(self, symbol: str, start_date: date, end_date: date) -> pd.DataFrame:
        from pytdx.config.hosts import hq_hosts
        from pytdx.hq import TdxHq_API

        canon = to_canonical_symbol(symbol)
        code6, _, exch = canon.partition(".")
        mkt = market_code_int(canon)  # SZ=0, SH=1, BJ=2
        api = TdxHq_API(heartbeat=False, auto_retry=False)
        connected = False
        for _name, ip, port in hq_hosts[: self.max_hosts]:
            try:
                if api.connect(ip, port, time_out=self.timeout_sec):
                    connected = True
                    break
            except Exception:
                continue
        if not connected:
            raise ConnectionError("Unable to reach any TDX TCP 7709 host")

        try:
            bars = api.get_security_bars(9, mkt, code6, 0, 800)
        finally:
            api.disconnect()

        if not bars:
            return pd.DataFrame()
        df = pd.DataFrame(bars)
        df["date"] = pd.to_datetime(df["datetime"].str.slice(0, 10))
        df["volume"] = pd.to_numeric(df["vol"], errors="coerce") * 100.0  # hands -> shares
        df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
        df["symbol"] = canon
        df = df[["date", "open", "high", "low", "close", "volume", "amount", "symbol"]]
        df = df[(df["date"] >= pd.Timestamp(start_date)) & (df["date"] <= pd.Timestamp(end_date))]
        cleaned = self._cleaner.clean(df)
        if not self._validator.validate(cleaned, require_adjusted=False):
            raise ValueError(f"TdxTcpAdapter validation failed for {canon}")
        return cleaned


class DualSourceMarketAdapter:
    """Primary + Fallback batch fetcher returning explicit `BatchFetchResult`."""

    def __init__(self, primary: object, fallback: object | None = None, tertiary: object | None = None) -> None:
        self._primary = primary
        self._fallback = fallback
        self._tertiary = tertiary

    @classmethod
    def build_default_failover(cls) -> DualSourceMarketAdapter:
        from .tdxdata_adapter import TdxDataFastAdapter
        return cls(primary=TdxDataFastAdapter(), fallback=TdxTcpAdapter(), tertiary=AkShareLiveAdapter())

    def fetch_batch(self, symbols: Sequence[str], start_date: date, end_date: date) -> BatchFetchResult:
        data: dict[str, pd.DataFrame] = {}
        failed: list[str] = []
        for raw_sym in symbols:
            canon = to_canonical_symbol(raw_sym)
            fetched: pd.DataFrame | None = None
            for adapter in (self._primary, self._fallback, self._tertiary):
                if adapter is None:
                    continue
                try:
                    df = adapter.fetch_daily_raw(canon, start_date, end_date)  # type: ignore[attr-defined]
                    if df is not None and not df.empty:
                        fetched = df
                        break
                except Exception:
                    continue
            if fetched is not None:
                data[canon] = fetched
            else:
                failed.append(canon)
        return BatchFetchResult(data=data, failed_symbols=tuple(failed), partial_batches=1 if failed else 0)

    def fetch_daily_bars(self, symbol: str, start_date: date, end_date: date) -> pd.DataFrame:
        """Single-symbol fetch with the same primary→fallback→tertiary failover as `fetch_batch`.

        Returns the first adapter's non-empty raw daily frame, else an empty DataFrame.
        Never raises on adapter failure — a failed symbol simply yields an empty frame so
        batch callers (e.g. the 5,200-stock sync) can keep going and count it as failed.
        """
        canon = to_canonical_symbol(symbol)
        for adapter in (self._primary, self._fallback, self._tertiary):
            if adapter is None:
                continue
            try:
                df = adapter.fetch_daily_raw(canon, start_date, end_date)  # type: ignore[attr-defined]
                if df is not None and not df.empty:
                    return df
            except Exception:
                continue
        return pd.DataFrame()
