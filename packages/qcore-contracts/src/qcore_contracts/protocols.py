"""Runtime-checkable protocols in L0 qcore-contracts (Python 3.11+ modern typing)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class MarketDataProvider(Protocol):
    def get_price(
        self,
        symbol: str,
        adjust: str = "qfq",
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object: ...

    def get_minute(self, symbol: str, freq: int = 5) -> object: ...

    def fetch_realtime_quotes(self, symbols: Sequence[str]) -> dict[str, Mapping[str, float | str]]: ...


@runtime_checkable
class FundamentalProvider(Protocol):
    def get_snapshot(self, symbol: str, as_of_date: str) -> object: ...

    def resolve_industry(self, symbol: str, as_of_date: str) -> tuple[str, str]: ...


@runtime_checkable
class TradeCalendarProtocol(Protocol):
    def is_trading_day(self, dt: date) -> bool: ...

    def next_trading_day(self, dt: date) -> date: ...


@runtime_checkable
class MetadataProtocol(Protocol):
    def get_delist_date(self, symbol: str) -> str | None: ...

    def is_st(self, symbol: str, as_of_date: str | None = None) -> bool: ...


@runtime_checkable
class PostMarketHookProtocol(Protocol):
    def on_post_market_complete(self, trade_date: str, packets: Sequence[object]) -> dict[str, object]: ...


@runtime_checkable
class BrokerExecutionProtocol(Protocol):
    """Vendor-neutral broker execution gateway protocol (QMT / PTrade / Paper)."""

    def submit_order(
        self,
        order_id: str,
        symbol: str,
        side: str,
        shares: int,
        limit_price: float,
        **kwargs: Any,
    ) -> object: ...

    def cancel_order(self, order_id: str, **kwargs: Any) -> object: ...

    def query_order(self, order_id: str) -> object | None: ...

    def query_positions(self) -> dict[str, int]: ...

    def query_account(self, **kwargs: Any) -> dict[str, float]: ...
