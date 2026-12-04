"""
PaperVenue: wypełnienie zlecenia rynkowego po cenie odniesienia +- poślizg, opłata fee_pct od wartości.

Cena odniesienia = close ostatniej zamkniętej świecy 1h (= open następnej, na której backtest wchodzi).
Idempotentne: zlecenie z istniejącym client_order_id zwraca zapisane wypełnienie.
"""

from typing import Any, Dict, Sequence

from .domain import ExecutionSettings, Fill, Order, Position, SymbolRules, apply_fill
from .ports import ExecutionRepository


class PaperVenue:
    simulates_funding = True          # funding liczy rebalans ze stawek z panelu
    deviations: list = []             # wypełnienie zawsze po cenie odniesienia +- poślizg

    def __init__(self, repo: ExecutionRepository, settings: ExecutionSettings):
        self.repo = repo
        self.settings = settings

    async def positions(self, account_id: int) -> Dict[str, Position]:
        return await self.repo.positions(account_id)

    async def cash(self, account: Dict[str, Any], positions: Dict[str, Position]) -> float:
        """Kapitał startowy + zrealizowany PnL - opłaty + funding (z pozycji, nie przyrostowo)."""
        return float(account["starting_equity"]) + sum(p.realized_pnl - p.fees + p.funding
                                                       for p in positions.values())

    async def rules(self, symbols: Sequence[str]) -> Dict[str, SymbolRules]:
        return {s: SymbolRules() for s in symbols}

    async def place_market(self, account_id: int, rebalance_id: int, order: Order, at: int) -> Fill:
        existing = await self.repo.fill_by_client_id(order.client_order_id)
        if existing is not None:
            return existing
        slip = self.settings.slippage_pct / 100.0
        price = order.price_ref * (1 + slip if order.side == "buy" else 1 - slip)
        fee = order.qty * price * self.settings.fee_pct / 100.0
        position = (await self.repo.positions(account_id)).get(order.symbol, Position(order.symbol))
        updated, realized = apply_fill(position, order.signed_qty, price, fee)
        fill = Fill(order.client_order_id, order.symbol, order.side, order.qty, price, fee, at,
                    order.reduce_only, realized)
        await self.repo.record_fill(account_id, rebalance_id, fill, updated)
        return fill

    async def reconcile(self, account_id: int) -> Dict[str, Any]:
        return {"venue": "paper", "differences": []}
