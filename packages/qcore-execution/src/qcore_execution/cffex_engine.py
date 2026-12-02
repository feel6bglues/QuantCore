"""Fixed CFFEX Index Futures Engine with explicit FuturesSide enum & 10x close-today (平今) fee."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class FuturesSide(StrEnum):
    LONG_OPEN = "LONG_OPEN"
    SHORT_OPEN = "SHORT_OPEN"
    LONG_CLOSE = "LONG_CLOSE"
    SHORT_CLOSE = "SHORT_CLOSE"
    LONG_CLOSE_TODAY = "LONG_CLOSE_TODAY"
    SHORT_CLOSE_TODAY = "SHORT_CLOSE_TODAY"


_MULTIPLIERS = {
    "IF": 300.0,
    "IH": 300.0,
    "IC": 200.0,
    "IM": 200.0,
}


@dataclass(frozen=True, slots=True)
class CFFEXFill:
    contract: str
    side: FuturesSide
    lots: int
    price: float
    notional_cny: float
    fee_cny: float
    margin_required_cny: float


class CFFEXFuturesEngine:
    """Simulates CFFEX IF/IH/IC/IM fills with accurate 10x close-today fee multiplier."""

    def __init__(
        self,
        open_fee_rate: float = 0.000023,       # 0.23 bps
        close_today_multiplier: float = 10.0,  # 2.3 bps for 平今
        margin_rate: float = 0.12,
    ) -> None:
        self.open_fee_rate = float(open_fee_rate)
        self.close_today_multiplier = float(close_today_multiplier)
        self.margin_rate = float(margin_rate)

    def execute(self, contract: str, side: FuturesSide, lots: int, price: float) -> CFFEXFill:
        if not isinstance(side, FuturesSide):
            raise TypeError(f"side must be a FuturesSide enum, got {type(side).__name__}")
        if lots <= 0 or price <= 0:
            raise ValueError("lots and price must be positive.")

        prefix = contract[:2].upper()
        if prefix not in _MULTIPLIERS:
            raise ValueError(f"Unsupported CFFEX contract prefix: {contract}")

        notional = float(lots * price * _MULTIPLIERS[prefix])
        is_close_today = side in (FuturesSide.LONG_CLOSE_TODAY, FuturesSide.SHORT_CLOSE_TODAY)
        rate = self.open_fee_rate * (self.close_today_multiplier if is_close_today else 1.0)
        fee = float(notional * rate)
        margin = float(notional * self.margin_rate) if side in (FuturesSide.LONG_OPEN, FuturesSide.SHORT_OPEN) else 0.0

        return CFFEXFill(
            contract=contract.upper(),
            side=side,
            lots=int(lots),
            price=float(price),
            notional_cny=notional,
            fee_cny=fee,
            margin_required_cny=margin,
        )
