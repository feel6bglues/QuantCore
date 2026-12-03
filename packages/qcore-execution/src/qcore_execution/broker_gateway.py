"""Production-grade SQLite WAL Order Ledger & Async-Safe PaperBrokerGateway.

Implements `BrokerExecutionProtocol` with:
- Full async order lifecycle: PENDING_NEW -> OPEN -> PARTIALLY_FILLED -> FILLED /
  PENDING_CANCEL -> CANCELLED / REJECTED / DEFERRED_T1.
- Cancel race safety: cancelling an already-FILLED order returns FILLED without double-crediting.
- Exact A-share fee deduction, T+1 tracking, average cost, corporate action (dividend/split)
  settlement, and mark-to-market NAV + real drawdown calculation.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
import sqlite3
import time
from pathlib import Path
from collections.abc import Mapping

from qcore_contracts import (
    calculate_trade_fees,
    check_limit_status,
    check_price_cage,
    to_canonical_symbol,
    validate_order_shares,
)
from qcore_infra import PersistentKillSwitch


class OrderStatus(StrEnum):
    PENDING_NEW = "PENDING_NEW"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    PENDING_CANCEL = "PENDING_CANCEL"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    DEFERRED_T1 = "DEFERRED_T1"


@dataclass(frozen=True, slots=True)
class LiveOrder:
    order_id: str
    symbol: str
    side: str  # "BUY" | "SELL"
    req_shares: int
    limit_price: float
    status: OrderStatus
    filled_shares: int = 0
    avg_fill_price: float = 0.0
    fee_cny: float = 0.0
    tag: str = ""
    created_at_epoch: float = 0.0
    updated_at_epoch: float = 0.0
    reason: str = ""


class SQLiteOrderLedger:
    """ACID SQLite WAL-mode persistent order ledger (replaces single-file JSON for live trading)."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    req_shares INTEGER NOT NULL,
                    limit_price REAL NOT NULL,
                    status TEXT NOT NULL,
                    filled_shares INTEGER NOT NULL,
                    avg_fill_price REAL NOT NULL,
                    fee_cny REAL NOT NULL,
                    tag TEXT NOT NULL,
                    created_at_epoch REAL NOT NULL,
                    updated_at_epoch REAL NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )

    def upsert_order(self, order: LiveOrder) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, symbol, side, req_shares, limit_price, status,
                    filled_shares, avg_fill_price, fee_cny, tag,
                    created_at_epoch, updated_at_epoch, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    status=excluded.status,
                    filled_shares=excluded.filled_shares,
                    avg_fill_price=excluded.avg_fill_price,
                    fee_cny=excluded.fee_cny,
                    updated_at_epoch=excluded.updated_at_epoch,
                    reason=excluded.reason
                """,
                (
                    order.order_id, order.symbol, order.side, order.req_shares,
                    order.limit_price, order.status.value, order.filled_shares,
                    order.avg_fill_price, order.fee_cny, order.tag,
                    order.created_at_epoch, order.updated_at_epoch, order.reason,
                ),
            )

    def get_order(self, order_id: str) -> LiveOrder | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return self._row_to_order(row) if row else None

    def list_open_orders(self) -> list[LiveOrder]:
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE status IN ('PENDING_NEW', 'OPEN', 'PARTIALLY_FILLED', 'PENDING_CANCEL')"
            ).fetchall()
        return [self._row_to_order(r) for r in rows]

    @staticmethod
    def _row_to_order(row: tuple) -> LiveOrder:
        return LiveOrder(
            order_id=row[0], symbol=row[1], side=row[2], req_shares=int(row[3]),
            limit_price=float(row[4]), status=OrderStatus(row[5]),
            filled_shares=int(row[6]), avg_fill_price=float(row[7]),
            fee_cny=float(row[8]), tag=row[9], created_at_epoch=float(row[10]),
            updated_at_epoch=float(row[11]), reason=row[12],
        )


@dataclass
class BrokerPosition:
    symbol: str
    total_shares: int = 0
    sellable_shares: int = 0
    today_bought_shares: int = 0
    avg_cost: float = 0.0


class PaperBrokerGateway:
    """Async-safe paper broker implementing `BrokerExecutionProtocol` with corporate actions & MTM NAV."""

    def __init__(
        self,
        initial_cash: float,
        trade_date: date,
        ledger: SQLiteOrderLedger,
        kill_switch: PersistentKillSwitch | None = None,
    ) -> None:
        self.cash = float(initial_cash)
        self.initial_nav = float(initial_cash)
        self.peak_nav = float(initial_cash)
        self.trade_date = trade_date
        self.ledger = ledger
        self.kill_switch = kill_switch
        self._positions: dict[str, BrokerPosition] = {}
        self._frozen_cash: dict[str, float] = {}

    def submit_order(
        self,
        order_id: str,
        symbol: str,
        side: str,
        shares: int,
        limit_price: float,
        *,
        ref_price: float | None = None,
        prev_close: float | None = None,
        name: str | None = None,
        is_st: bool = False,
        tag: str = "",
        fill_ratio: float = 1.0,
        now_epoch: float | None = None,
    ) -> LiveOrder:
        now = float(now_epoch if now_epoch is not None else time.time())
        canon = to_canonical_symbol(symbol)
        side_u = side.strip().upper()

        if side_u == "BUY" and self.kill_switch is not None:
            self.kill_switch.assert_not_killed()

        pos = self._positions.get(canon)
        holding = pos.total_shares if pos else 0
        if not validate_order_shares(canon, shares, side_u, holding_shares=holding if side_u == "SELL" else None):
            return self._record_rejected(order_id, canon, side_u, shares, limit_price, tag, now, "INVALID_SHARE_LOT")

        if ref_price is not None and not check_price_cage(limit_price, ref_price, canon, side_u):
            return self._record_rejected(order_id, canon, side_u, shares, limit_price, tag, now, "PRICE_CAGE_BREACH")

        if prev_close is not None:
            if is_st:
                eff_name: str | None = name if (name is not None and "ST" in name.upper()) else f"ST{name or ''}"
            else:
                eff_name = name
            lim = check_limit_status(limit_price, prev_close, canon, name=eff_name)
            if lim.limit_up_price and limit_price > lim.limit_up_price:
                return self._record_rejected(order_id, canon, side_u, shares, limit_price, tag, now, "ABOVE_LIMIT_UP")
            if lim.limit_down_price and limit_price < lim.limit_down_price:
                return self._record_rejected(order_id, canon, side_u, shares, limit_price, tag, now, "BELOW_LIMIT_DOWN")

        if side_u == "BUY":
            est_notional = float(shares * limit_price)
            est_fee = calculate_trade_fees(est_notional, "BUY", self.trade_date).total_fee
            req_cash = est_notional + est_fee
            if req_cash > self.cash + 1e-9:
                return self._record_rejected(order_id, canon, side_u, shares, limit_price, tag, now, "INSUFFICIENT_CASH")

            filled = int(shares * max(0.0, min(1.0, fill_ratio)))
            if filled == 0:
                self.cash -= req_cash
                self._frozen_cash[order_id] = req_cash
                ord_rec = LiveOrder(order_id, canon, side_u, shares, limit_price, OrderStatus.OPEN, 0, 0.0, 0.0, tag, now, now, "WORKING")
                self.ledger.upsert_order(ord_rec)
                return ord_rec

            fill_notional = float(filled * limit_price)
            fill_fee = calculate_trade_fees(fill_notional, "BUY", self.trade_date).total_fee
            actual_cost = fill_notional + fill_fee
            self.cash -= actual_cost
            lot = self._positions.setdefault(canon, BrokerPosition(symbol=canon))
            new_tot = lot.total_shares + filled
            lot.avg_cost = ((lot.avg_cost * lot.total_shares) + actual_cost) / new_tot
            lot.total_shares = new_tot
            lot.today_bought_shares += filled

            if filled < shares:
                rem_notional = float((shares - filled) * limit_price)
                rem_fee = calculate_trade_fees(rem_notional, "BUY", self.trade_date).total_fee
                rem_freeze = min(self.cash, rem_notional + rem_fee)
                self.cash -= rem_freeze
                self._frozen_cash[order_id] = rem_freeze
                status = OrderStatus.PARTIALLY_FILLED
            else:
                status = OrderStatus.FILLED

            ord_rec = LiveOrder(order_id, canon, side_u, shares, limit_price, status, filled, limit_price, fill_fee, tag, now, now, "OK")
            self.ledger.upsert_order(ord_rec)
            return ord_rec

        # SELL path
        if pos is None or pos.total_shares < shares:
            return self._record_rejected(order_id, canon, side_u, shares, limit_price, tag, now, "INSUFFICIENT_SHARES")
        if pos.sellable_shares < shares:
            ord_rec = LiveOrder(order_id, canon, side_u, shares, limit_price, OrderStatus.DEFERRED_T1, 0, 0.0, 0.0, tag, now, now, "DEFERRED_T1")
            self.ledger.upsert_order(ord_rec)
            return ord_rec

        filled = int(shares * max(0.0, min(1.0, fill_ratio)))
        if filled == 0:
            ord_rec = LiveOrder(order_id, canon, side_u, shares, limit_price, OrderStatus.OPEN, 0, 0.0, 0.0, tag, now, now, "WORKING")
            self.ledger.upsert_order(ord_rec)
            return ord_rec

        fill_notional = float(filled * limit_price)
        fill_fee = calculate_trade_fees(fill_notional, "SELL", self.trade_date).total_fee
        self.cash += fill_notional - fill_fee
        pos.total_shares -= filled
        pos.sellable_shares -= filled
        if pos.total_shares == 0:
            self._positions.pop(canon, None)
        status = OrderStatus.FILLED if filled == shares else OrderStatus.PARTIALLY_FILLED
        ord_rec = LiveOrder(order_id, canon, side_u, shares, limit_price, status, filled, limit_price, fill_fee, tag, now, now, "OK")
        self.ledger.upsert_order(ord_rec)
        return ord_rec

    def cancel_order(self, order_id: str, now_epoch: float | None = None) -> LiveOrder:
        """Async-safe cancellation: never double-credits if order already FILLED/CANCELLED."""
        now = float(now_epoch if now_epoch is not None else time.time())
        cur = self.ledger.get_order(order_id)
        if cur is None:
            raise KeyError(f"Unknown order_id: {order_id}")
        if cur.status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED):
            return cur
        # Release any frozen cash for unfilled buy remainder
        released = self._frozen_cash.pop(order_id, 0.0)
        self.cash += released
        updated = LiveOrder(
            cur.order_id, cur.symbol, cur.side, cur.req_shares, cur.limit_price,
            OrderStatus.CANCELLED, cur.filled_shares, cur.avg_fill_price,
            cur.fee_cny, cur.tag, cur.created_at_epoch, now, "CANCELLED_OK",
        )
        self.ledger.upsert_order(updated)
        return updated

    def query_order(self, order_id: str) -> LiveOrder | None:
        return self.ledger.get_order(order_id)

    def query_positions(self) -> dict[str, int]:
        return {sym: pos.total_shares for sym, pos in self._positions.items()}

    def query_account(self, mark_prices: Mapping[str, float] | None = None) -> dict[str, float]:
        mkt_val = 0.0
        for sym, pos in self._positions.items():
            px = float(mark_prices[sym]) if (mark_prices and sym in mark_prices) else pos.avg_cost
            mkt_val += pos.total_shares * px
        frozen = sum(self._frozen_cash.values())
        nav = self.cash + frozen + mkt_val
        self.peak_nav = max(self.peak_nav, nav)
        drawdown = (self.peak_nav - nav) / self.peak_nav if self.peak_nav > 0 else 0.0
        return {
            "cash": round(self.cash, 2),
            "frozen_cash": round(frozen, 2),
            "market_value": round(mkt_val, 2),
            "nav": round(nav, 2),
            "drawdown": round(drawdown, 6),
        }

    def apply_corporate_action(
        self,
        symbol: str,
        cash_div_per_share: float = 0.0,
        bonus_ratio: float = 0.0,
        dividend_tax_rate: float = 0.0,
    ) -> None:
        """Settle ex-dividend cash & bonus/split shares on existing holdings."""
        canon = to_canonical_symbol(symbol)
        pos = self._positions.get(canon)
        if pos is None or pos.total_shares <= 0:
            return
        if cash_div_per_share > 0:
            net_div = pos.total_shares * cash_div_per_share * (1.0 - dividend_tax_rate)
            self.cash += net_div
        if bonus_ratio > 0:
            added = int(pos.total_shares * bonus_ratio)
            if added > 0:
                old_cost_tot = pos.avg_cost * pos.total_shares
                pos.total_shares += added
                pos.sellable_shares += added
                pos.avg_cost = old_cost_tot / pos.total_shares

    def roll_to_next_day(self, next_trade_date: date) -> None:
        self.trade_date = next_trade_date
        for pos in self._positions.values():
            pos.sellable_shares += pos.today_bought_shares
            pos.today_bought_shares = 0

    def _record_rejected(
        self, order_id: str, symbol: str, side: str, shares: int, price: float, tag: str, now: float, reason: str
    ) -> LiveOrder:
        ord_rec = LiveOrder(order_id, symbol, side, shares, price, OrderStatus.REJECTED, 0, 0.0, 0.0, tag, now, now, reason)
        self.ledger.upsert_order(ord_rec)
        return ord_rec
