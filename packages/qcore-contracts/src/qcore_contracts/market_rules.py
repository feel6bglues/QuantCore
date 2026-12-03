"""Zero-IO A-share board rules, exact fen price-limit calculation, lot rules, and fee math.

Fixes all P0 trading-rule bugs identified in the 5-expert audit:
- Board-first then ST: ChiNext/STAR ST stays +-20%; only Main-board ST is +-5%.
- Comprehensive registration system: Main/GEM/STAR IPO days 1-5 & BSE day 1 have no price limit.
- Exact fen rounding (`Decimal` ROUND_HALF_UP to 0.01 CNY) for limit-up/down checks.
- Split `(min_buy_shares, buy_step_shares)`: STAR=(200, 1), Main/GEM/BSE=(100, 100); odd-lot sell allowed.
- Pure fee math with zero YAML/disk IO.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
from decimal import Decimal, ROUND_HALF_UP

from .exceptions import InvalidOrderRuleError
from .symbol import BoardType, detect_board_type

STAMP_DUTY_POST_2023 = 0.0005    # 0.05% sell-only since 2023-08-28
STAMP_DUTY_PRE_2023 = 0.0010     # 0.10% sell-only prior to 2023-08-28
STAMP_DUTY_CUTOFF = datetime.date(2023, 8, 28)
TRANSFER_FEE_RATE = 0.00001      # 0.01‰ both sides across SH/SZ/BJ A-shares
DEFAULT_COMMISSION_RATE = 0.00025
DEFAULT_MIN_COMMISSION = 5.0


@dataclass(frozen=True, slots=True)
class BoardRule:
    board: BoardType
    limit_pct: float
    min_buy_shares: int
    buy_step_shares: int
    ipo_unlimited_days: int


@dataclass(frozen=True, slots=True)
class LimitPriceStatus:
    limit_up_price: float | None
    limit_down_price: float | None
    is_limit_up: bool
    is_limit_down: bool
    effective_limit_pct: float | None


@dataclass(frozen=True, slots=True)
class TradeFeeBreakdown:
    commission: float
    stamp_duty: float
    transfer_fee: float
    total_fee: float


def _is_st_name(name: str | None) -> bool:
    if not name:
        return False
    upper = name.strip().upper()
    return upper.startswith(("ST", "*ST", "S*ST", "SST"))


def get_board_rule(symbol: str, name: str | None = None) -> BoardRule:
    """Return exact A-share board rule (Board-first then ST!)."""
    board = detect_board_type(symbol)
    is_st = _is_st_name(name)
    if board == BoardType.STAR:
        return BoardRule(board=board, limit_pct=0.20, min_buy_shares=200, buy_step_shares=1, ipo_unlimited_days=5)
    if board == BoardType.GEM:
        return BoardRule(board=board, limit_pct=0.20, min_buy_shares=100, buy_step_shares=100, ipo_unlimited_days=5)
    if board == BoardType.BSE:
        return BoardRule(board=board, limit_pct=0.30, min_buy_shares=100, buy_step_shares=1, ipo_unlimited_days=1)
    # Main board: ST is +-5%, normal is +-10%
    return BoardRule(
        board=board,
        limit_pct=0.05 if is_st else 0.10,
        min_buy_shares=100,
        buy_step_shares=100,
        ipo_unlimited_days=5,
    )


def round_to_fen(price: float) -> float:
    return float(Decimal(str(price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def check_limit_status(
    price: float,
    pre_close: float,
    symbol: str,
    name: str | None = None,
    trading_days_listed: int | None = None,
) -> LimitPriceStatus:
    """Compute exact fen-rounded A-share limit-up/down prices and status."""
    if pre_close <= 0 or price <= 0:
        raise InvalidOrderRuleError(f"price={price} and pre_close={pre_close} must be positive")

    rule = get_board_rule(symbol, name=name)
    if trading_days_listed is not None and 1 <= trading_days_listed <= rule.ipo_unlimited_days:
        return LimitPriceStatus(
            limit_up_price=None,
            limit_down_price=None,
            is_limit_up=False,
            is_limit_down=False,
            effective_limit_pct=None,
        )

    pc_dec = Decimal(str(pre_close))
    pct_dec = Decimal(str(rule.limit_pct))
    up_px = float((pc_dec * (Decimal("1") + pct_dec)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    down_px = float((pc_dec * (Decimal("1") - pct_dec)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    px_fen = round_to_fen(price)
    return LimitPriceStatus(
        limit_up_price=up_px,
        limit_down_price=down_px,
        is_limit_up=px_fen >= up_px,
        is_limit_down=px_fen <= down_px,
        effective_limit_pct=rule.limit_pct,
    )


def validate_order_shares(
    symbol: str,
    shares: int,
    side: str,
    holding_shares: int | None = None,
) -> bool:
    """Validate A-share order share quantity across MAIN/GEM/STAR/BSE boards.

    - BUY: follows board `(min_buy_shares, buy_step_shares)` — STAR `(200, 1)`, BSE `(100, 1)`, Main/GEM `(100, 100)`.
    - SELL: when `holding_shares` is provided:
      * Full liquidation (`shares == holding_shares`) is ALWAYS allowed (including odd lots).
      * Partial sell requires `shares >= rule.min_buy_shares` and `(shares - rule.min_buy_shares) % rule.buy_step_shares == 0`
        (so STAR allows >=200 in 1-share steps, BSE allows >=100 in 1-share steps, Main/GEM requires 100-share multiples).
    """
    if shares <= 0:
        return False
    rule = get_board_rule(symbol)
    if side.strip().upper() == "SELL":
        if holding_shares is not None:
            if shares > holding_shares:
                return False
            if shares == holding_shares:
                return True
            if holding_shares < rule.min_buy_shares:
                return False
            if shares < rule.min_buy_shares:
                return False
            return (shares - rule.min_buy_shares) % rule.buy_step_shares == 0
        return True
    if shares < rule.min_buy_shares:
        return False
    return (shares - rule.min_buy_shares) % rule.buy_step_shares == 0


def round_buy_shares(symbol: str, raw_shares: int | float) -> int:
    """Round desired buy shares down to legal board lot (`STAR >=200 step 1`, `BSE >=100 step 1`, `Main/GEM 100-lot`)."""
    if raw_shares <= 0:
        return 0
    rule = get_board_rule(symbol)
    n = int(raw_shares // 1)
    if n < rule.min_buy_shares:
        return 0
    if rule.buy_step_shares <= 1:
        return n
    return rule.min_buy_shares + ((n - rule.min_buy_shares) // rule.buy_step_shares) * rule.buy_step_shares


def round_sell_shares(symbol: str, delta_shares: float, sellable_shares: int) -> int:
    """Round desired sell shares to legal board lot (allowing full liquidation of odd lots)."""
    if sellable_shares <= 0 or delta_shares <= 0:
        return 0
    if delta_shares >= sellable_shares - 1e-6:
        return int(sellable_shares)
    rule = get_board_rule(symbol)
    if sellable_shares < rule.min_buy_shares:
        return int(sellable_shares)
    n = int(delta_shares // 1)
    if n < rule.min_buy_shares:
        return 0
    if rule.buy_step_shares <= 1:
        return min(n, int(sellable_shares))
    qty = rule.min_buy_shares + ((n - rule.min_buy_shares) // rule.buy_step_shares) * rule.buy_step_shares
    return min(qty, int(sellable_shares))


def check_price_cage(price: float, ref_price: float, symbol: str, side: str) -> bool:
    """Check continuous auction price cage: Main/GEM/STAR +/-2%, BSE +/-5%."""
    if price <= 0 or ref_price <= 0:
        return False
    board = detect_board_type(symbol)
    cage_pct = 0.05 if board == BoardType.BSE else 0.02
    s = side.strip().upper()
    if s == "BUY":
        return price <= round_to_fen(ref_price * (1.0 + cage_pct))
    return price >= round_to_fen(ref_price * (1.0 - cage_pct))


def get_stamp_duty_rate(trade_date: datetime.date | None = None) -> float:
    if trade_date is None or trade_date >= STAMP_DUTY_CUTOFF:
        return STAMP_DUTY_POST_2023
    return STAMP_DUTY_PRE_2023


def calculate_trade_fees(
    notional: float,
    side: str,
    trade_date: datetime.date | None = None,
    commission_rate: float = DEFAULT_COMMISSION_RATE,
    min_commission: float = DEFAULT_MIN_COMMISSION,
) -> TradeFeeBreakdown:
    """Pure A-share transaction fee calculation (zero IO)."""
    if notional <= 0:
        return TradeFeeBreakdown(0.0, 0.0, 0.0, 0.0)
    side_u = side.strip().upper()
    commission = max(notional * commission_rate, min_commission)
    stamp_duty = notional * get_stamp_duty_rate(trade_date) if side_u == "SELL" else 0.0
    transfer_fee = notional * TRANSFER_FEE_RATE
    total = commission + stamp_duty + transfer_fee
    return TradeFeeBreakdown(
        commission=round(commission, 4),
        stamp_duty=round(stamp_duty, 4),
        transfer_fee=round(transfer_fee, 4),
        total_fee=round(total, 4),
    )
