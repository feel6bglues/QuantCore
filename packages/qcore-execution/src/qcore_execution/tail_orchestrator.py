"""Modular Tail-Trading Phase Orchestrator (<160 LOC): Pre-Market SLA -> 14:50 Alloc -> 14:54 Watchdog -> EOD Recon."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from collections.abc import Mapping, Sequence

from qcore_contracts import BrokerExecutionProtocol
from qcore_data import FreshnessValidator
from qcore_infra import PersistentKillSwitch

from .broker_gateway import LiveOrder, OrderStatus
from .execution_core import AtomicTailAllocator, OrderIntent
from .reconciler import EODReconciler, ReconciliationReport


@dataclass(frozen=True, slots=True)
class WatchdogAction:
    order_id: str
    symbol: str
    action: str  # "CANCEL_BUY" | "CHASE_REPRICE_SELL"
    new_price: float | None = None


class TailPhaseOrchestrator:
    """Coordinates V1.0 minimal live-ready trading loop with Fail-Closed SLA & KillSwitch gates."""

    def __init__(
        self,
        broker: BrokerExecutionProtocol,
        kill_switch: PersistentKillSwitch,
        allocator: AtomicTailAllocator | None = None,
        reconciler: EODReconciler | None = None,
        buy_timeout_sec: float = 120.0,
        fee_buffer_rate: float = 0.001,
    ) -> None:
        self.broker = broker
        self.kill_switch = kill_switch
        self.allocator = allocator or AtomicTailAllocator()
        self.reconciler = reconciler or EODReconciler()
        self.buy_timeout_sec = float(buy_timeout_sec)
        self.fee_buffer_rate = float(fee_buffer_rate)

    def run_pre_market_gate(self, sla_path: Path | str) -> dict[str, object]:
        self.kill_switch.assert_not_killed()
        return FreshnessValidator.assert_sla_green(sla_path)

    def run_tail_allocation_1450(
        self,
        intents: Sequence[OrderIntent],
        available_slots: int,
        existing_industry_weights: Mapping[str, float] | None = None,
        mark_prices: Mapping[str, float] | None = None,
        now_epoch: float = 1000.0,
    ) -> list[LiveOrder]:
        self.kill_switch.assert_not_killed()
        acct = self.broker.query_account(mark_prices=mark_prices)
        nav = float(acct["nav"])
        # Reserve fee + slippage buffer so clearing never rejects approved allocations
        usable_cash = float(acct["cash"]) * (1.0 - self.fee_buffer_rate)
        decs, _, _ = self.allocator.allocate_batch(
            intents,
            nav=nav,
            available_cash=usable_cash,
            available_slots=available_slots,
            existing_industry_weights=existing_industry_weights,
            kill_switch=self.kill_switch,
        )
        submitted: list[LiveOrder] = []
        price_by_sym = {i.symbol: i.price for i in intents}
        for idx, d in enumerate(decs):
            if not d.approved or d.shares <= 0:
                continue
            px = price_by_sym.get(d.symbol, d.notional_cny / d.shares)
            oid = f"tail_{int(now_epoch)}_{idx:02d}_{d.symbol.replace('.', '_')}"
            order = self.broker.submit_order(
                order_id=oid, symbol=d.symbol, side="BUY", shares=d.shares,
                limit_price=px, ref_price=px, now_epoch=now_epoch,
            )
            if isinstance(order, LiveOrder):
                submitted.append(order)
        return submitted

    def run_watchdog_1454(
        self,
        open_orders: Sequence[LiveOrder],
        now_epoch: float,
        latest_prices: Mapping[str, float],
    ) -> list[WatchdogAction]:
        """Cancel stale BUY orders before SZ 14:57 lock; chase-reprice stalled PROTECTIVE_EXIT sells."""
        actions: list[WatchdogAction] = []
        for ord_rec in open_orders:
            if ord_rec.status not in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED):
                continue
            if ord_rec.side == "BUY" and (now_epoch - ord_rec.created_at_epoch) >= self.buy_timeout_sec:
                self.broker.cancel_order(ord_rec.order_id, now_epoch=now_epoch)
                actions.append(WatchdogAction(ord_rec.order_id, ord_rec.symbol, "CANCEL_BUY"))
            elif ord_rec.side == "SELL" and ord_rec.tag == "PROTECTIVE_EXIT":
                mkt_px = latest_prices.get(ord_rec.symbol)
                if mkt_px is not None and mkt_px < ord_rec.limit_price:
                    # Never cancel without re-pegging: emit aggressive chase-reprice instruction
                    actions.append(WatchdogAction(ord_rec.order_id, ord_rec.symbol, "CHASE_REPRICE_SELL", new_price=mkt_px))
        return actions

    def run_eod_recon(
        self,
        expected_cash: float,
        expected_positions: Mapping[str, int],
        next_trade_date: date | None = None,
    ) -> ReconciliationReport:
        acct = self.broker.query_account()
        pos = self.broker.query_positions()
        rep = self.reconciler.reconcile(
            local_cash=expected_cash,
            local_positions=expected_positions,
            broker_cash=float(acct["cash"]),
            broker_positions=pos,
            kill_switch=self.kill_switch,
        )
        if rep.matched and next_trade_date is not None and hasattr(self.broker, "roll_to_next_day"):
            roll_fn = getattr(self.broker, 'roll_to_next_day', None)
            if callable(roll_fn):
                roll_fn(next_trade_date)
        return rep
