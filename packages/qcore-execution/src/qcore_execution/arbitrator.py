"""UnifiedSignalArbitrator with Absolute Sell Priority."""

from __future__ import annotations

from collections.abc import Sequence

from qcore_contracts import CandidateSignal, TradingSignal, to_canonical_symbol


_SELL_ACTIONS = {"SELL", "FORCE_EXIT", "PROTECTIVE_EXIT"}
_BUY_ACTIONS = {"BUY", "ADD", "EXECUTE_BUY"}


class UnifiedSignalArbitrator:
    """Arbitrates multiple candidate signals for a symbol with ABSOLUTE SELL PRIORITY."""

    def __init__(self, min_buy_confidence: float = 0.5) -> None:
        self.min_buy_confidence = float(min_buy_confidence)

    def arbitrate(self, symbol: str, candidates: Sequence[CandidateSignal]) -> TradingSignal:
        canon = to_canonical_symbol(symbol)
        if not candidates:
            return TradingSignal(action="HOLD", symbol=canon, reason="NO_CANDIDATES")

        # P0 Rule: ANY sell / protective exit immediately overrides all buy candidates
        sells = [c for c in candidates if c.action.upper() in _SELL_ACTIONS or c.direction < 0]
        if sells:
            top_sell = max(sells, key=lambda c: (c.confidence, abs(c.strength)))
            return TradingSignal(
                action="SELL",
                symbol=canon,
                confidence=float(top_sell.confidence),
                source=top_sell.source,
                shares=int(top_sell.shares),
                reason=f"ABSOLUTE_SELL_PRIORITY:{top_sell.source}",
                metadata={"sell_count": len(sells)},
            )

        buys = [
            c
            for c in candidates
            if (c.action.upper() in _BUY_ACTIONS or c.direction > 0)
            and c.confidence >= self.min_buy_confidence
        ]
        if buys:
            top_buy = max(buys, key=lambda c: (c.confidence * max(c.strength, 0.0), c.confidence))
            return TradingSignal(
                action="BUY",
                symbol=canon,
                confidence=float(top_buy.confidence),
                source=top_buy.source,
                shares=int(top_buy.shares),
                reason=f"BUY_ARBITRATED:{top_buy.source}",
                metadata={"buy_count": len(buys)},
            )

        return TradingSignal(action="HOLD", symbol=canon, reason="BELOW_CONFIDENCE_THRESHOLD")
