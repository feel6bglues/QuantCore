"""Runtime-checkable protocols in L0 qcore-contracts (Python 3.11+ modern typing)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class MarketDataProvider(Protocol):
    """Protocol for historical daily/minute OHLCV and realtime quote providers."""

    def get_price(
        self,
        symbol: str,
        adjust: str = "qfq",
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> object:
        """Return historical daily OHLCV bars for `symbol` under the requested `adjust` mode."""
        ...

    def get_minute(self, symbol: str, freq: int = 5) -> object:
        """Return intraday minute bars for `symbol` at `freq`-minute intervals."""
        ...

    def fetch_realtime_quotes(self, symbols: Sequence[str]) -> dict[str, Mapping[str, float | str]]:
        """Return latest snapshot quotes keyed by canonical symbol."""
        ...


@runtime_checkable
class FundamentalProvider(Protocol):
    """Protocol for point-in-time fundamental snapshots and industry classification lookups."""

    def get_snapshot(self, symbol: str, as_of_date: str) -> object:
        """Return the latest point-in-time fundamental snapshot available on `as_of_date`."""
        ...

    def resolve_industry(self, symbol: str, as_of_date: str) -> tuple[str, str]:
        """Return `(industry_code, industry_name)` valid on `as_of_date`."""
        ...


@runtime_checkable
class TradeCalendarProtocol(Protocol):
    """Protocol for A-share exchange trading calendar queries."""

    def is_trading_day(self, dt: date) -> bool:
        """Return True if `dt` is an A-share exchange trading day."""
        ...

    def next_trading_day(self, dt: date) -> date:
        """Return the strictly next A-share exchange trading day after `dt`."""
        ...


@runtime_checkable
class MetadataProtocol(Protocol):
    """Protocol for point-in-time listing, delisting, and ST status metadata."""

    def get_delist_date(self, symbol: str) -> str | None:
        """Return ISO delisting date for `symbol`, or None if still listed."""
        ...

    def is_st(self, symbol: str, as_of_date: str | None = None) -> bool:
        """Return True if `symbol` carries ST/*ST status on `as_of_date`."""
        ...


@runtime_checkable
class PostMarketHookProtocol(Protocol):
    """Protocol for post-market pipeline completion callbacks."""

    def on_post_market_complete(self, trade_date: str, packets: Sequence[object]) -> dict[str, object]:
        """Process completed post-market evidence packets for `trade_date` and return status metadata."""
        ...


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
    ) -> object:
        """Submit a limit order and return the resulting order state record."""
        ...

    def cancel_order(self, order_id: str, **kwargs: Any) -> object:
        """Request cancellation of `order_id` safely without double-crediting filled legs."""
        ...

    def query_order(self, order_id: str) -> object | None:
        """Look up the latest persisted state of `order_id`, or None if unknown."""
        ...

    def query_positions(self) -> dict[str, int]:
        """Return current total share holdings keyed by canonical symbol."""
        ...

    def query_account(self, **kwargs: Any) -> dict[str, float]:
        """Return mark-to-market account metrics (`cash`, `market_value`, `nav`, `drawdown`)."""
        ...
