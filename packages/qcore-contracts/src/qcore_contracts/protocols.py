"""Runtime-checkable protocols in L0 qcore-contracts."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable


@runtime_checkable
class MarketDataProvider(Protocol):
    def get_price(
        self,
        symbol: str,
        adjust: str = "qfq",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Any: ...

    def get_minute(self, symbol: str, freq: int = 5) -> Any: ...

    def fetch_realtime_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]: ...


@runtime_checkable
class FundamentalProvider(Protocol):
    def get_snapshot(self, symbol: str, as_of_date: str) -> Any: ...

    def resolve_industry(self, symbol: str, as_of_date: str) -> Tuple[str, str]: ...


@runtime_checkable
class TradeCalendarProtocol(Protocol):
    def is_trading_day(self, dt: Any) -> bool: ...

    def next_trading_day(self, dt: Any) -> Any: ...


@runtime_checkable
class MetadataProtocol(Protocol):
    def get_delist_date(self, symbol: str) -> Optional[str]: ...

    def is_st(self, symbol: str, as_of_date: Optional[str] = None) -> bool: ...


@runtime_checkable
class PostMarketHookProtocol(Protocol):
    def on_post_market_complete(self, trade_date: str, packets: List[Any]) -> Dict[str, Any]: ...


@runtime_checkable
class BrokerExecutionProtocol(Protocol):
    """Vendor-neutral broker execution gateway protocol (QMT / PTrade / Paper)."""

    def submit_order(self, order_id: str, symbol: str, side: str, shares: int, limit_price: float, **kwargs: Any) -> Any: ...

    def cancel_order(self, order_id: str, **kwargs: Any) -> Any: ...

    def query_order(self, order_id: str) -> Any: ...

    def query_positions(self) -> Dict[str, int]: ...

    def query_account(self, **kwargs: Any) -> Dict[str, float]: ...
