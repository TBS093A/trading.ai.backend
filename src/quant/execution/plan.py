"""
plan_rebalance: wagi docelowe -> zlecenia (czysta funkcja, sekcja 11 projektu).

qty_docelowe = w * kapitał / cena. Zmiana poniżej min_trade_notional jest pomijana - chyba że wagą docelową
jest zero (pozycja zamykana zawsze w całości). Przejście przez zero = dwa zlecenia: reduce_only do zera
i otwarcie po drugiej stronie. Wszystkie redukcje przed wszystkimi zwiększeniami.

client_order_id = q{konto}-{rebalans}-{kontrakt}-{r|i} - ponowienie przebiegu nie składa zlecenia drugi raz.
"""

import math
from typing import Mapping

from .domain import Order, RebalancePlan, SymbolRules

EPS = 1e-12


def client_order_id(account_id: int, rebalance_id: int, symbol: str, leg: str) -> str:
    return f"q{account_id}-{rebalance_id}-{symbol}-{leg}"[:64]


def round_step(qty: float, step: float) -> float:
    if step <= 0:
        return qty
    return math.floor(qty / step + 1e-9) * step


def plan_rebalance(account_id: int, rebalance_id: int, equity: float, targets: Mapping[str, float],
                   positions: Mapping[str, float], prices: Mapping[str, float],
                   rules: Mapping[str, SymbolRules], min_trade_notional: float) -> RebalancePlan:
    plan = RebalancePlan()
    reductions, increases = [], []
    for symbol in sorted(set(targets) | {s for s, q in positions.items() if abs(q) > EPS}):
        weight = float(targets.get(symbol, 0.0))
        current = float(positions.get(symbol, 0.0))
        price = prices.get(symbol)
        if price is None or not price > 0:
            if abs(weight) > EPS or abs(current) > EPS:
                plan.skipped.append({"symbol": symbol, "reason": "no_price"})
            continue
        r = rules.get(symbol, SymbolRules())
        closing = abs(weight) <= EPS
        target = 0.0 if closing else weight * equity / price
        delta = target - current
        if abs(delta) <= EPS:
            continue
        if not closing and abs(delta) * price < min_trade_notional:
            plan.skipped.append({"symbol": symbol, "reason": "min_trade_notional", "notional": abs(delta) * price})
            continue
        # część redukująca: od bieżącej pozycji w stronę zera (najwyżej do zera)
        if abs(current) > EPS and (delta > 0) != (current > 0):
            reduce_qty = min(abs(delta), abs(current))
            if not closing:
                reduce_qty = round_step(reduce_qty, r.step_size)
            if reduce_qty > EPS:
                side = "buy" if current < 0 else "sell"
                reductions.append(Order(symbol, side, reduce_qty, True,
                                        client_order_id(account_id, rebalance_id, symbol, "r"), price))
            delta -= math.copysign(reduce_qty, delta)
        # część zwiększająca (nowa / większa pozycja, albo reszta po przejściu przez zero)
        inc = round_step(abs(delta), r.step_size)
        if inc > EPS:
            if inc < r.min_qty or inc * price < max(r.min_notional, min_trade_notional if not closing else 0.0):
                plan.skipped.append({"symbol": symbol, "reason": "below_exchange_minimum", "qty": inc})
                continue
            side = "buy" if delta > 0 else "sell"
            increases.append(Order(symbol, side, inc, False,
                                   client_order_id(account_id, rebalance_id, symbol, "i"), price))
    plan.orders = reductions + increases
    return plan
