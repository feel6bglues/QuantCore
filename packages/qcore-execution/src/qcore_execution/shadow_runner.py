"""Production Shadow-Trading Engine (Stage C / v3.0.0).

Bridges continuous multi-tier target weights to exact A-share lot-compliant orders executed
through `PaperBrokerGateway`, persisted in `SQLiteOrderLedger` (WAL), guarded by
`PersistentKillSwitch` + `FreshnessValidator`, and verified daily by `EODReconciler`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
from pathlib import Path
from typing import Any
from collections.abc import Mapping

from qcore_contracts import to_canonical_symbol
from qcore_data import FreshnessValidator
from qcore_infra import PersistentKillSwitch, atomic_write_json, read_json_locked

from .broker_gateway import BrokerPosition, LiveOrder, OrderStatus, PaperBrokerGateway, SQLiteOrderLedger
from .reconciler import EODReconciler, ReconciliationReport


@dataclass(frozen=True, slots=True)
class ShadowDaySummary:
    trade_date: str
    nav_cny: float
    cash_cny: float
    market_value_cny: float
    drawdown: float
    n_positions: int
    orders_submitted: int
    orders_filled: int
    orders_rejected: int
    orders_deferred_t1: int
    total_fee_cny: float
    reconciled: bool
    cash_diff_cny: float
    kill_switch_triggered: bool


class ShadowTradingSession:
    """Crash-recoverable daily shadow-trading session backed by SQLite WAL + atomic JSON state."""

    def __init__(
        self,
        state_dir: Path | str,
        initial_cash: float = 1_000_000.0,
        min_order_cny: float = 5_000.0,
        cash_buffer_ratio: float = 0.005,
    ) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / "shadow_state.json"
        self.ledger_path = self.state_dir / "shadow_orders.sqlite"
        self.kill_switch_path = self.state_dir / "kill_switch.json"
        self.reports_dir = self.state_dir / "reports"
        self.reports_dir.mkdir(parents=True, exist_ok=True)

        self.initial_cash = float(initial_cash)
        self.min_order_cny = float(min_order_cny)
        self.cash_buffer_ratio = float(cash_buffer_ratio)
        self.ledger = SQLiteOrderLedger(self.ledger_path)
        self.kill_switch = PersistentKillSwitch(self.kill_switch_path)
        self.reconciler = EODReconciler(cash_tol_cny=0.05)

    def _load_or_init_broker(self, trade_date: date) -> tuple[PaperBrokerGateway, list[dict[str, Any]]]:
        """Restore broker state from atomic checkpoint or initialize a fresh session."""
        if not self.state_path.exists():
            broker = PaperBrokerGateway(
                initial_cash=self.initial_cash,
                trade_date=trade_date,
                ledger=self.ledger,
                kill_switch=self.kill_switch,
            )
            return broker, []

        raw = read_json_locked(self.state_path)
        last_dt = date.fromisoformat(str(raw["last_trade_date"]))
        broker = PaperBrokerGateway(
            initial_cash=float(raw["cash"]),
            trade_date=last_dt,
            ledger=self.ledger,
            kill_switch=self.kill_switch,
        )
        broker.initial_nav = float(raw.get("initial_nav", self.initial_cash))
        broker.peak_nav = float(raw.get("peak_nav", broker.initial_nav))
        for sym, p in dict(raw.get("positions", {})).items():
            canon = to_canonical_symbol(sym)
            broker._positions[canon] = BrokerPosition(
                symbol=canon,
                total_shares=int(p["total_shares"]),
                sellable_shares=int(p["sellable_shares"]),
                today_bought_shares=int(p.get("today_bought_shares", 0)),
                avg_cost=float(p["avg_cost"]),
            )
        if trade_date > last_dt:
            broker.roll_to_next_day(trade_date)
        return broker, list(raw.get("nav_history", []))

    def _save_state(
        self,
        broker: PaperBrokerGateway,
        trade_date: date,
        nav_history: list[dict[str, Any]],
    ) -> None:
        pos_dump = {
            sym: {
                "total_shares": pos.total_shares,
                "sellable_shares": pos.sellable_shares,
                "today_bought_shares": pos.today_bought_shares,
                "avg_cost": round(pos.avg_cost, 6),
            }
            for sym, pos in sorted(broker._positions.items())
            if pos.total_shares > 0
        }
        payload = {
            "last_trade_date": trade_date.isoformat(),
            "initial_nav": round(broker.initial_nav, 2),
            "peak_nav": round(broker.peak_nav, 2),
            "cash": round(broker.cash, 6),
            "positions": pos_dump,
            "nav_history": nav_history,
        }
        atomic_write_json(self.state_path, payload)

    @staticmethod
    def round_buy_shares(symbol: str, raw_shares: float) -> int:
        """Round buy shares to legal A-share lots (STAR 688xxx: >=200 & 1-share step; others: 100-lot)."""
        canon = to_canonical_symbol(symbol)
        if raw_shares <= 0:
            return 0
        if canon.startswith("688"):
            n = int(math.floor(raw_shares))
            return n if n >= 200 else 0
        return int(math.floor(raw_shares / 100.0)) * 100

    @staticmethod
    def round_sell_shares(symbol: str, delta_shares: float, sellable_shares: int) -> int:
        """Round sell shares to legal A-share lots (allowing full liquidation of odd lots)."""
        if sellable_shares <= 0 or delta_shares <= 0:
            return 0
        if delta_shares >= sellable_shares - 1e-6:
            return int(sellable_shares)
        canon = to_canonical_symbol(symbol)
        if canon.startswith("688"):
            qty = int(math.floor(delta_shares))
            if qty >= 200:
                return min(qty, sellable_shares)
            return sellable_shares if (sellable_shares < 200) else 0
        qty = int(math.floor(delta_shares / 100.0)) * 100
        return min(qty, sellable_shares)

    def plan_lot_compliant_orders(
        self,
        broker: PaperBrokerGateway,
        target_weights: Mapping[str, float],
        exec_prices: Mapping[str, float],
        nav_cny: float,
    ) -> tuple[list[tuple[str, str, int, float]], list[tuple[str, str, int, float]]]:
        """Compute (sell_orders, buy_orders) in exact legal A-share lots."""
        usable_nav = float(nav_cny) * max(0.0, 1.0 - self.cash_buffer_ratio)
        sells: list[tuple[str, str, int, float]] = []
        buys: list[tuple[str, str, int, float]] = []

        norm_targets: dict[str, float] = {}
        for sym, w in target_weights.items():
            if w > 1e-8:
                norm_targets[to_canonical_symbol(sym)] = float(w)

        all_syms = sorted(set(broker._positions.keys()) | set(norm_targets.keys()))
        for sym in all_syms:
            px = float(exec_prices.get(sym, 0.0))
            if not math.isfinite(px) or px <= 0.0:
                continue
            pos = broker._positions.get(sym)
            cur_shares = pos.total_shares if pos else 0
            sellable = pos.sellable_shares if pos else 0
            tgt_val = norm_targets.get(sym, 0.0) * usable_nav
            cur_val = cur_shares * px
            diff_val = tgt_val - cur_val

            if diff_val < 0:
                # Liquidate completely if target is 0, else apply min_order_cny threshold
                if norm_targets.get(sym, 0.0) <= 1e-8 or abs(diff_val) >= self.min_order_cny:
                    delta_sh = cur_shares if norm_targets.get(sym, 0.0) <= 1e-8 else abs(diff_val) / px
                    qty = self.round_sell_shares(sym, delta_sh, sellable)
                    if qty > 0:
                        sells.append((sym, "SELL", qty, px))
            elif diff_val >= self.min_order_cny:
                qty = self.round_buy_shares(sym, diff_val / px)
                if qty > 0:
                    buys.append((sym, "BUY", qty, px))

        # Execute largest buys first so cash allocation prioritizes core positions
        buys.sort(key=lambda item: item[2] * item[3], reverse=True)
        return sells, buys

    def run_trading_day(
        self,
        trade_date: date,
        target_weights: Mapping[str, float],
        open_prices: Mapping[str, float],
        close_prices: Mapping[str, float],
        prev_closes: Mapping[str, float] | None = None,
        sla_path: Path | str | None = None,
        tag: str = "STAGE_C_SHADOW",
    ) -> ShadowDaySummary:
        """Execute a complete Fail-Closed shadow trading day with EOD reconciliation."""
        # 1. Fail-Closed Pre-Market Gate
        self.kill_switch.assert_not_killed()
        if sla_path is not None:
            FreshnessValidator.assert_sla_green(sla_path)

        broker, nav_history = self._load_or_init_broker(trade_date)
        open_norm = {to_canonical_symbol(k): float(v) for k, v in open_prices.items()}
        close_norm = {to_canonical_symbol(k): float(v) for k, v in close_prices.items()}
        prev_norm = {to_canonical_symbol(k): float(v) for k, v in prev_closes.items()} if prev_closes else {}

        pre_acct = broker.query_account(mark_prices=open_norm)
        sells, buys = self.plan_lot_compliant_orders(broker, target_weights, open_norm, pre_acct["nav"])

        # Track independent shadow ledger for EODReconciler verification
        expected_cash = broker.cash
        expected_pos: dict[str, int] = dict(broker.query_positions())

        submitted: list[LiveOrder] = []
        seq = 0
        for batch in (sells, buys):
            for sym, side, qty, px in batch:
                seq += 1
                oid = f"{trade_date.strftime('%Y%m%d')}_{side}_{sym.replace('.', '')}_{seq:04d}"
                ord_res = broker.submit_order(
                    order_id=oid,
                    symbol=sym,
                    side=side,
                    shares=qty,
                    limit_price=px,
                    ref_price=px,
                    prev_close=prev_norm.get(sym),
                    tag=tag,
                )
                submitted.append(ord_res)
                if ord_res.status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED) and ord_res.filled_shares > 0:
                    notional = ord_res.filled_shares * ord_res.avg_fill_price
                    if side == "BUY":
                        expected_cash -= notional + ord_res.fee_cny
                        expected_pos[sym] = expected_pos.get(sym, 0) + ord_res.filled_shares
                    else:
                        expected_cash += notional - ord_res.fee_cny
                        rem = expected_pos.get(sym, 0) - ord_res.filled_shares
                        if rem <= 0:
                            expected_pos.pop(sym, None)
                        else:
                            expected_pos[sym] = rem

        # 2. EOD Mark-to-Market & Strict Reconciliation
        eod_acct = broker.query_account(mark_prices=close_norm)
        recon: ReconciliationReport = self.reconciler.reconcile(
            local_cash=expected_cash,
            local_positions=expected_pos,
            broker_cash=broker.cash,
            broker_positions=broker.query_positions(),
            kill_switch=self.kill_switch,
        )

        n_filled = sum(1 for o in submitted if o.status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED))
        n_rejected = sum(1 for o in submitted if o.status == OrderStatus.REJECTED)
        n_def_t1 = sum(1 for o in submitted if o.status == OrderStatus.DEFERRED_T1)
        tot_fee = round(sum(o.fee_cny for o in submitted), 2)

        summary = ShadowDaySummary(
            trade_date=trade_date.isoformat(),
            nav_cny=eod_acct["nav"],
            cash_cny=eod_acct["cash"],
            market_value_cny=eod_acct["market_value"],
            drawdown=eod_acct["drawdown"],
            n_positions=len(broker.query_positions()),
            orders_submitted=len(submitted),
            orders_filled=n_filled,
            orders_rejected=n_rejected,
            orders_deferred_t1=n_def_t1,
            total_fee_cny=tot_fee,
            reconciled=recon.matched,
            cash_diff_cny=recon.cash_diff_cny,
            kill_switch_triggered=recon.kill_switch_triggered,
        )

        nav_history.append(
            {
                "date": summary.trade_date,
                "nav": summary.nav_cny,
                "cash": summary.cash_cny,
                "market_value": summary.market_value_cny,
                "drawdown": summary.drawdown,
                "n_positions": summary.n_positions,
                "orders_filled": summary.orders_filled,
                "fee_cny": summary.total_fee_cny,
                "reconciled": summary.reconciled,
            }
        )
        self._save_state(broker, trade_date, nav_history)

        report_json = self.reports_dir / f"shadow_report_{summary.trade_date}.json"
        atomic_write_json(
            report_json,
            {
                "summary": {
                    "trade_date": summary.trade_date,
                    "nav_cny": summary.nav_cny,
                    "cash_cny": summary.cash_cny,
                    "market_value_cny": summary.market_value_cny,
                    "drawdown": summary.drawdown,
                    "n_positions": summary.n_positions,
                    "orders_submitted": summary.orders_submitted,
                    "orders_filled": summary.orders_filled,
                    "orders_rejected": summary.orders_rejected,
                    "orders_deferred_t1": summary.orders_deferred_t1,
                    "total_fee_cny": summary.total_fee_cny,
                    "reconciled": summary.reconciled,
                    "cash_diff_cny": summary.cash_diff_cny,
                    "kill_switch_triggered": summary.kill_switch_triggered,
                },
                "positions": broker.query_positions(),
            },
        )
        return summary
