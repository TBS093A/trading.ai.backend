"""
BinanceVenue: rebalans portfela wzorów na Binance USDT-M Futures (testnet w F5) - port ExecutionVenue.

Na istniejącym adapterze src/trading/binance_futures.py (podpis HMAC, filtry symbolu, idempotencja po
client order id, one-way mode, margin isolated):

- place_market: MARKET (reduceOnly dla redukcji) z client_order_id z planu. Najpierw pytanie giełdy o ten id
  - zlecenie przyjęte w przerwanym przebiegu nie jest wystawiane drugi raz. Wypełnienie (ilość, średnia cena,
  prowizja z userTrades) z giełdy, nie z ceny odniesienia;
- rules: stepSize, minQty, min notional z exchangeInfo; kontrakt, którego giełda nie ma (testnet ma mniej
  symboli niż mainnet) -> nieosiągalne minimum, plan go pomija;
- cash: saldo portfela z giełdy (opłaty i funding nalicza giełda - simulates_funding = False);
- reconcile: giełda wygrywa - pozycja netto na każdym symbolu (nasze i obce) -> quant_positions.

Konto wzorów musi mieć giełdę (klucz API) tylko dla siebie: pozycja netto na symbolu jest wspólna dla
wszystkiego, co handluje tym kluczem (REST odrzuca drugie konto na tej samej giełdzie).
"""

import logging
from typing import Any, Dict, List, Sequence

from ...trading.binance_futures import BinanceFuturesExchange, futures_symbol
from .domain import ExecutionSettings, Fill, Order, Position, SymbolRules, apply_fill
from .ports import ExecutionRepository

logger = logging.getLogger(__name__)

UNTRADABLE = SymbolRules(step_size=0.0, min_qty=float("inf"), min_notional=float("inf"))


class FillError(Exception):
    pass


class BinanceVenue:
    simulates_funding = False

    def __init__(self, exchange: BinanceFuturesExchange, repo: ExecutionRepository, settings: ExecutionSettings,
                 name: str = "binance_futures_testnet"):
        self.ex = exchange
        self.repo = repo
        self.settings = settings
        self.name = name
        self.deviations: List[Dict[str, Any]] = []

    async def positions(self, account_id: int) -> Dict[str, Position]:
        return await self.repo.positions(account_id)

    async def cash(self, account: Dict[str, Any], positions: Dict[str, Position]) -> float:
        return await self.ex.balance()

    async def rules(self, symbols: Sequence[str]) -> Dict[str, SymbolRules]:
        out = {}
        for s in symbols:
            r = await self.ex.rules(s)
            out[s] = UNTRADABLE if r is None else SymbolRules(float(r.step_size), float(r.min_qty),
                                                              float(r.min_notional))
        return out

    async def place_market(self, account_id: int, rebalance_id: int, order: Order, at: int) -> Fill:
        recorded = await self.repo.fill_by_client_id(order.client_order_id)
        if recorded is not None:
            return recorded
        row = {"symbol": order.symbol, "side": order.side, "order_type": "market", "qty": order.qty,
               "purpose": "reduce" if order.reduce_only else "entry", "client_order_id": order.client_order_id}
        state = await self.ex.get(row)              # przyjęte w przerwanym przebiegu?
        if state is None:
            rules = await self.ex.rules(order.symbol)
            if rules is None:
                raise FillError(f"{order.symbol}: symbol not tradable on {self.name}")
            if not order.reduce_only:
                await self.ex.prepare(order.symbol, self.settings.leverage)
            state = await self.ex.place(row, rules)
        if state.filled_qty <= 0:
            raise FillError(f"{order.symbol}: market order {order.client_order_id} not filled ({state.status})")
        if not state.avg_price > 0:      # the adapter guarantees a price (PriceUnavailable); never book a 0
            raise FillError(f"{order.symbol}: market order {order.client_order_id} filled without a price")
        fee = await self.ex.commission(order.symbol, state.fill_order_id)
        if fee is None:
            fee = state.filled_qty * state.avg_price * self.settings.fee_pct / 100.0
        deviation = abs(state.avg_price / order.price_ref - 1) * 100 if order.price_ref else 0.0
        if deviation > self.settings.max_fill_deviation_pct:
            self.deviations.append({"symbol": order.symbol, "price_ref": order.price_ref,
                                    "fill": state.avg_price, "deviation_pct": round(deviation, 3)})
        signed = state.filled_qty if order.side == "buy" else -state.filled_qty
        position = (await self.repo.positions(account_id)).get(order.symbol, Position(order.symbol))
        updated, realized = apply_fill(position, signed, state.avg_price, fee)
        fill = Fill(order.client_order_id, order.symbol, order.side, state.filled_qty, state.avg_price, fee, at,
                    order.reduce_only, realized)
        await self.repo.record_fill(account_id, rebalance_id, fill, updated)
        return fill

    async def reconcile(self, account_id: int) -> Dict[str, Any]:
        """Giełda wygrywa: ilość i cena wejścia z positionRisk. Zwraca listę rozbieżności (poprawionych w bazie)."""
        exchange = {s: p for s, p in (await self.ex.all_positions()).items()}
        db = await self.repo.positions(account_id)
        db_by_symbol = {futures_symbol(s): p for s, p in db.items()}
        differences, fixed = [], []
        for sym in sorted(set(exchange) | {s for s, p in db_by_symbol.items() if abs(p.qty) > 1e-12}):
            ex_amt = exchange[sym].amount if sym in exchange else 0.0
            p = db_by_symbol.get(sym, Position(sym))
            rules = await self.ex.rules(sym)
            tolerance = float(rules.step_size) / 2 if rules else 1e-9
            if abs(ex_amt - p.qty) <= tolerance:
                continue
            differences.append({"symbol": sym, "exchange": ex_amt, "db": p.qty})
            p.qty = ex_amt
            p.avg_price = exchange[sym].entry_price if sym in exchange else 0.0
            fixed.append(p)
        if fixed:
            await self.repo.save_positions(account_id, fixed)
        return {"venue": self.name, "differences": differences}
