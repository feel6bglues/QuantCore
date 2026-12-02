"""Separated Buy/Sell ExecutionWatchdog, Atomic OrderStore, Atomic 14:50 Tail Allocator,
and Fixed DailyClearingHouse (DEFERRED_T1 / REJECTED_INSUFFICIENT_CASH)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import math
from pathlib import Path
from collections.abc import Mapping, Sequence

from qcore_contracts import calculate_trade_fees, round_buy_shares, to_canonical_symbol
from qcore_infra import PersistentKillSwitch, read_json_locked, update_json_atomic


@dataclass(frozen=True, slots=True)
class OrderRecord:
    order_id: str
    symbol: str
    side: str  # "BUY" | "SELL"
    shares: int
    price: float
    created_at_epoch: float
    status: str = "OPEN"  # OPEN | FILLED | CANCELLED | DEFERRED_T1 | REJECTED_INSUFFICIENT_CASH
    tag: str = ""  # e.g., "PROTECTIVE_EXIT"


class OrderStore:
    """Cross-process & thread-safe atomic JSON order store using `qcore_infra.update_json_atomic`."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def upsert(self, order: OrderRecord) -> None:
        def _mut(data: dict[str, object]) -> dict[str, object]:
            raw_orders = data.get("orders", {}) if isinstance(data, dict) else {}
            orders: dict[str, object] = dict(raw_orders) if isinstance(raw_orders, dict) else {}
            orders[order.order_id] = asdict(order)
            return {"orders": orders}

        update_json_atomic(self.path, _mut, default_factory=lambda: {"orders": {}})

    def list_orders(self) -> list[OrderRecord]:
        if not self.path.exists():
            return []
        data = read_json_locked(self.path)
        raw_orders = data.get("orders", {}) if isinstance(data, dict) else {}
        return [OrderRecord(**v) for v in raw_orders.values()]


class ExecutionWatchdog:
    """Physically separates BUY vs SELL timeout logic: NEVER cancels SELL or PROTECTIVE_EXIT."""

    def __init__(self, buy_timeout_seconds: float = 120.0) -> None:
        self.buy_timeout_seconds = float(buy_timeout_seconds)

    def select_orders_to_cancel(
        self, open_orders: Sequence[OrderRecord], now_epoch: float
    ) -> list[OrderRecord]:
        to_cancel: list[OrderRecord] = []
        for order in open_orders:
            if order.status != "OPEN":
                continue
            # P0 Hard Rule: NEVER cancel any SELL or PROTECTIVE_EXIT order!
            if order.side.upper() == "SELL" or order.tag.upper() == "PROTECTIVE_EXIT":
                continue
            if order.side.upper() == "BUY" and (now_epoch - order.created_at_epoch) >= self.buy_timeout_seconds:
                to_cancel.append(order)
        return to_cancel


@dataclass(frozen=True, slots=True)
class OrderIntent:
    symbol: str
    score: float
    price: float
    industry: str
    adv20_yi: float | None  # Pre-injected pre-market ADV20 in 100M CNY (Fail-Closed if None/NaN)
    target_weight: float


@dataclass(frozen=True, slots=True)
class AllocationDecision:
    symbol: str
    approved: bool
    shares: int
    notional_cny: float
    reason: str


class AtomicTailAllocator:
    """14:50 multi-symbol allocator: sorts descending by score and atomically deducts
    cash, open slots, and industry exposure per candidate with Fail-Closed ADV20 gate."""

    def __init__(
        self,
        min_adv20_yi: float = 0.5,
        max_industry_weight: float = 0.35,
    ) -> None:
        self.min_adv20_yi = float(min_adv20_yi)
        self.max_industry_weight = float(max_industry_weight)

    def allocate_batch(
        self,
        intents: Sequence[OrderIntent],
        nav: float,
        available_cash: float,
        available_slots: int,
        existing_industry_weights: Mapping[str, float] | None = None,
        kill_switch: PersistentKillSwitch | None = None,
    ) -> tuple[list[AllocationDecision], float, int]:
        if kill_switch is not None:
            kill_switch.assert_not_killed()
        rem_cash = float(available_cash)
        rem_slots = int(available_slots)
        ind_weights = dict(existing_industry_weights or {})
        decisions: list[AllocationDecision] = []

        # Sort strictly descending by score
        ordered = sorted(intents, key=lambda x: x.score, reverse=True)
        for item in ordered:
            canon = to_canonical_symbol(item.symbol)
            # Fail-Closed ADV20 check
            if item.adv20_yi is None or not math.isfinite(item.adv20_yi) or item.adv20_yi < self.min_adv20_yi:
                decisions.append(AllocationDecision(canon, False, 0, 0.0, "FAIL_CLOSED_ADV20"))
                continue
            if rem_slots <= 0:
                decisions.append(AllocationDecision(canon, False, 0, 0.0, "NO_SLOTS_REMAINING"))
                continue

            curr_ind = ind_weights.get(item.industry, 0.0)
            allowed_ind_w = max(0.0, self.max_industry_weight - curr_ind)
            eff_weight = min(item.target_weight, allowed_ind_w)
            if eff_weight <= 1e-6:
                decisions.append(AllocationDecision(canon, False, 0, 0.0, "INDUSTRY_CAP_REACHED"))
                continue

            budget = min(rem_cash, nav * eff_weight)
            raw_shares = int(budget // item.price) if item.price > 0 else 0
            shares = round_buy_shares(canon, raw_shares)
            if shares <= 0:
                decisions.append(AllocationDecision(canon, False, 0, 0.0, "INSUFFICIENT_CASH_FOR_MIN_LOT"))
                continue

            notional = float(shares * item.price)
            # Atomic deduction of cash, slot, and industry exposure
            rem_cash -= notional
            rem_slots -= 1
            ind_weights[item.industry] = curr_ind + (notional / nav if nav > 0 else 0.0)
            decisions.append(AllocationDecision(canon, True, shares, notional, "APPROVED"))

        return decisions, rem_cash, rem_slots


@dataclass
class PositionLot:
    symbol: str
    total_shares: int = 0
    sellable_shares: int = 0
    today_bought_shares: int = 0


@dataclass(frozen=True, slots=True)
class ClearingResult:
    symbol: str
    side: str
    status: str  # "FILLED" | "DEFERRED_T1" | "REJECTED_INSUFFICIENT_CASH" | "REJECTED_INSUFFICIENT_SHARES"
    filled_shares: int
    deferred_shares: int
    fee_cny: float
    cash_after: float


class DailyClearingHouse:
    """A-share T+1 clearing house: NEVER swallows T+1 sells and NEVER allows negative cash."""

    def __init__(self, initial_cash: float, trade_date: date, kill_switch: PersistentKillSwitch | None = None) -> None:
        self.cash = float(initial_cash)
        self.trade_date = trade_date
        self.kill_switch = kill_switch
        self.positions: dict[str, PositionLot] = {}

    def submit_buy(self, symbol: str, shares: int, price: float) -> ClearingResult:
        if self.kill_switch is not None:
            self.kill_switch.assert_not_killed()
        canon = to_canonical_symbol(symbol)
        notional = float(shares * price)
        fees = calculate_trade_fees(notional=notional, side="BUY", trade_date=self.trade_date)
        total_cost = notional + fees.total_fee

        # P0 Fix: Reject insufficient cash instead of allowing negative balance
        if total_cost > self.cash + 1e-9:
            return ClearingResult(
                symbol=canon,
                side="BUY",
                status="REJECTED_INSUFFICIENT_CASH",
                filled_shares=0,
                deferred_shares=0,
                fee_cny=0.0,
                cash_after=self.cash,
            )

        self.cash -= total_cost
        lot = self.positions.setdefault(canon, PositionLot(symbol=canon))
        lot.total_shares += shares
        lot.today_bought_shares += shares
        return ClearingResult(
            symbol=canon,
            side="BUY",
            status="FILLED",
            filled_shares=shares,
            deferred_shares=0,
            fee_cny=fees.total_fee,
            cash_after=self.cash,
        )

    def submit_sell(self, symbol: str, shares: int, price: float) -> ClearingResult:
        canon = to_canonical_symbol(symbol)
        lot = self.positions.get(canon)
        if lot is None or lot.total_shares < shares:
            return ClearingResult(
                symbol=canon,
                side="SELL",
                status="REJECTED_INSUFFICIENT_SHARES",
                filled_shares=0,
                deferred_shares=0,
                fee_cny=0.0,
                cash_after=self.cash,
            )

        # P0 Fix: Attempting to sell today's T+0 shares returns explicit DEFERRED_T1 (never swallowed)
        if lot.sellable_shares < shares:
            return ClearingResult(
                symbol=canon,
                side="SELL",
                status="DEFERRED_T1",
                filled_shares=0,
                deferred_shares=shares,
                fee_cny=0.0,
                cash_after=self.cash,
            )

        notional = float(shares * price)
        fees = calculate_trade_fees(notional=notional, side="SELL", trade_date=self.trade_date)
        self.cash += notional - fees.total_fee
        lot.total_shares -= shares
        lot.sellable_shares -= shares
        return ClearingResult(
            symbol=canon,
            side="SELL",
            status="FILLED",
            filled_shares=shares,
            deferred_shares=0,
            fee_cny=fees.total_fee,
            cash_after=self.cash,
        )

    def roll_to_next_day(self, next_trade_date: date) -> None:
        """Unlock all today_bought_shares into sellable_shares at T+1 market open."""
        self.trade_date = next_trade_date
        for lot in self.positions.values():
            lot.sellable_shares += lot.today_bought_shares
            lot.today_bought_shares = 0
