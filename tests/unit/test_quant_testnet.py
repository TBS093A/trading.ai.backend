"""Unit testy fazy F5: rebalans portfela wzorów na Binance USDT-M Futures (BinanceVenue) na atrapie /fapi
z wieloma symbolami - zlecenia MARKET z reduceOnly i client order id, filtry symbolu, prowizja z userTrades,
idempotencja po przerwanym przebiegu, rekoncyliacja (giełda wygrywa) i alert po rozbieżności po wykonaniu."""

import itertools
import unittest
from urllib.parse import parse_qsl, urlsplit

from src.quant.execution import ExecutionService, ExecutionSettings, Order, Position
from src.quant.execution.binance import BinanceVenue, FillError
from src.trading.binance_futures import BinanceFuturesClient, BinanceFuturesExchange, PriceUnavailable

from .test_quant_portfolio_execution import (NOW, FakeFormulas, FakePanels, MemoryAccounts, MemoryExecRepo,
                                             MemoryOutbox, make_formula)
from .test_quant_research import SYMBOLS, run, synthetic_panel

KEY, SECRET = "quant-test-key-not-real", "quant-test-secret-not-real"
FEE = 0.0004


class FakeFapi:
    """Atrapa /fapi dla wielu symboli: MARKET wypełniane od razu po cenie symbolu, pozycje netto, saldo."""

    def __init__(self, prices, balance=10_000.0, missing=(), step="0.001"):
        self.prices = dict(prices)
        self.balance = balance
        self.missing = set(missing)              # symbole, których testnet nie ma
        self.step = step
        self.orders = {}
        self.positions = {}                      # symbol -> [amt, entry]
        self.ids = itertools.count(1)
        self.calls = []
        self.drop_response = set()               # client id: zlecenie przyjęte, odpowiedź zgubiona (timeout)
        self.reject = {}                         # symbol -> (code, msg)
        self.hide_price = set()                  # client id: GET /order answers avgPrice "0" although filled
        self.trades_have_price = True            # userTrades still carry price/qty for hidden-price orders

    async def __call__(self, method, url, headers):
        parts = urlsplit(url)
        params = dict(parse_qsl(parts.query))
        params.pop("signature", None)
        self.calls.append((method, parts.path, params))
        handler = getattr(self, f"{method.lower()}_{parts.path.strip('/').replace('/', '_')}")
        return handler(params)

    def get_fapi_v1_exchangeInfo(self, p):
        return 200, {"symbols": [
            {"symbol": s, "status": "TRADING", "contractType": "PERPETUAL", "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.0001"},
                {"filterType": "LOT_SIZE", "stepSize": self.step, "minQty": self.step, "maxQty": "1000000"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"}]}
            for s in self.prices if s not in self.missing]}

    def get_fapi_v1_positionSide_dual(self, p):
        return 200, {"dualSidePosition": False}

    def get_fapi_v2_positionRisk(self, p):
        rows = [{"symbol": s, "positionAmt": str(a), "entryPrice": str(e), "markPrice": str(self.prices[s]),
                 "unRealizedProfit": "0", "leverage": "2", "marginType": "isolated", "positionSide": "BOTH"}
                for s, (a, e) in self.positions.items() if "symbol" not in p or p["symbol"] == s]
        if "symbol" in p and not rows:
            rows = [{"symbol": p["symbol"], "positionAmt": "0", "entryPrice": "0", "markPrice": "0",
                     "unRealizedProfit": "0", "leverage": "1", "marginType": "cross", "positionSide": "BOTH"}]
        return 200, rows

    def post_fapi_v1_marginType(self, p):
        return 200, {"code": 200, "msg": "success"}

    def post_fapi_v1_leverage(self, p):
        return 200, {"leverage": int(p["leverage"]), "symbol": p["symbol"]}

    def get_fapi_v2_balance(self, p):
        return 200, [{"asset": "USDT", "balance": str(self.balance)}]

    def post_fapi_v1_order(self, p):
        sym = p["symbol"]
        if sym in self.reject:
            code, msg = self.reject[sym]
            return 400, {"code": code, "msg": msg}
        qty = float(p["quantity"])
        signed = qty if p["side"] == "BUY" else -qty
        amt, entry = self.positions.get(sym, [0.0, 0.0])
        if p.get("reduceOnly") == "true":
            assert amt != 0 and (amt > 0) != (signed > 0) and qty <= abs(amt) + 1e-9, "reduceOnly zwiększa pozycję"
        price = self.prices[sym]
        if amt == 0 or (amt > 0) == (signed > 0):
            entry = (abs(amt) * entry + qty * price) / (abs(amt) + qty)
        else:
            closed = min(abs(amt), qty)
            self.balance += (price - entry) * closed * (1 if amt > 0 else -1)
            if qty > abs(amt):
                entry = price
        self.balance -= price * qty * FEE
        new = round(amt + signed, 8)
        if new:
            self.positions[sym] = [new, entry]
        else:
            self.positions.pop(sym, None)
        o = {"orderId": next(self.ids), "clientOrderId": p["newClientOrderId"], "symbol": sym, "side": p["side"],
             "type": "MARKET", "origQty": p["quantity"], "executedQty": p["quantity"], "avgPrice": str(price),
             "status": "FILLED", "reduceOnly": p.get("reduceOnly") == "true", "updateTime": 1}
        self.orders[o["clientOrderId"]] = o
        if o["clientOrderId"] in self.drop_response:
            self.drop_response.discard(o["clientOrderId"])
            raise TimeoutError("odpowiedź zgubiona")
        return 200, dict(o)

    def get_fapi_v1_order(self, p):
        if "orderId" in p:
            o = next((o for o in self.orders.values() if str(o["orderId"]) == p["orderId"]), None)
        else:
            o = self.orders.get(p.get("origClientOrderId"))
        if o and o["clientOrderId"] in self.hide_price:          # FILLED, executedQty set, no price in the order
            o = {**o, "avgPrice": "0"}
        return (200, dict(o)) if o else (400, {"code": -2013, "msg": "Order does not exist."})

    def get_fapi_v1_userTrades(self, p):
        o = next((o for o in self.orders.values() if str(o["orderId"]) == p["orderId"]), None)
        if o["clientOrderId"] in self.hide_price and not self.trades_have_price:
            return 200, []
        fee = float(o["executedQty"]) * float(o["avgPrice"]) * FEE
        return 200, [{"orderId": o["orderId"], "commission": f"{fee:.8f}", "commissionAsset": "USDT",
                      "price": o["avgPrice"], "qty": o["executedQty"]}]

    def posted_orders(self):
        return [p for m, path, p in self.calls if m == "POST" and path == "/fapi/v1/order"]


def exchange(fake):
    return BinanceFuturesExchange(BinanceFuturesClient(KEY, SECRET, "https://testnet.example", transport=fake))


class TestBinanceVenue(unittest.TestCase):
    def setUp(self):
        self.fake = FakeFapi({"AAAUSDT": 10.0, "BBBUSDT": 2.0}, missing=["CCCUSDT"])
        self.repo = MemoryExecRepo()
        self.venue = BinanceVenue(exchange(self.fake), self.repo, ExecutionSettings())

    def test_market_fill_from_exchange_with_commission(self):
        fill = run(self.venue.place_market(1, 1, Order("AAAUSDT", "buy", 5.0, False, "q1-1-AAAUSDT-i", 10.0), 0))
        self.assertEqual((fill.qty, fill.price), (5.0, 10.0))
        self.assertAlmostEqual(fill.fee, 5 * 10 * FEE)
        self.assertEqual(self.repo.positions_[1]["AAAUSDT"].qty, 5.0)
        sent = self.fake.posted_orders()[0]
        self.assertEqual((sent["type"], sent["side"], sent["newClientOrderId"]), ("MARKET", "BUY", "q1-1-AAAUSDT-i"))
        self.assertNotIn("reduceOnly", sent)
        self.assertTrue(any(path == "/fapi/v1/leverage" for _, path, _ in self.fake.calls))

    def test_reduce_only_and_realized(self):
        run(self.venue.place_market(1, 1, Order("AAAUSDT", "buy", 5.0, False, "a", 10.0), 0))
        self.fake.prices["AAAUSDT"] = 12.0
        fill = run(self.venue.place_market(1, 2, Order("AAAUSDT", "sell", 5.0, True, "b", 12.0), 0))
        self.assertEqual(self.fake.posted_orders()[-1]["reduceOnly"], "true")
        self.assertAlmostEqual(fill.realized_pnl, 10.0)
        self.assertEqual(self.repo.positions_[1]["AAAUSDT"].qty, 0.0)

    def test_lost_response_is_not_resent(self):
        self.fake.drop_response.add("q1-1-BBBUSDT-i")
        with self.assertRaises(TimeoutError):
            run(self.venue.place_market(1, 1, Order("BBBUSDT", "sell", 100.0, False, "q1-1-BBBUSDT-i", 2.0), 0))
        fill = run(self.venue.place_market(1, 1, Order("BBBUSDT", "sell", 100.0, False, "q1-1-BBBUSDT-i", 2.0), 0))
        self.assertEqual(len(self.fake.posted_orders()), 1)          # drugie wystawienie nie poszło
        self.assertEqual(fill.qty, 100.0)
        self.assertEqual(self.fake.positions["BBBUSDT"][0], -100.0)

    def test_resumed_fill_without_price_in_the_order_takes_it_from_trades(self):
        # #24: resuming reads the existing order; GET answers FILLED with avgPrice "0" and no cumQuote
        cid = "q1-1-BBBUSDT-i"
        self.fake.drop_response.add(cid)
        self.fake.hide_price.add(cid)
        with self.assertRaises(TimeoutError):
            run(self.venue.place_market(1, 1, Order("BBBUSDT", "sell", 100.0, False, cid, 2.0), 0))
        fill = run(self.venue.place_market(1, 1, Order("BBBUSDT", "sell", 100.0, False, cid, 2.0), 0))
        self.assertEqual((fill.qty, fill.price), (100.0, 2.0))          # price from userTrades
        self.assertEqual(len(self.fake.posted_orders()), 1)

    def test_resumed_fill_without_any_price_is_not_booked_nor_resent(self):
        cid = "q1-1-BBBUSDT-i"
        self.fake.drop_response.add(cid)
        self.fake.hide_price.add(cid)
        self.fake.trades_have_price = False
        with self.assertRaises(TimeoutError):
            run(self.venue.place_market(1, 1, Order("BBBUSDT", "sell", 100.0, False, cid, 2.0), 0))
        with self.assertRaises(PriceUnavailable):
            run(self.venue.place_market(1, 1, Order("BBBUSDT", "sell", 100.0, False, cid, 2.0), 0))
        self.assertEqual(len(self.fake.posted_orders()), 1)          # no second POST
        self.assertNotIn("BBBUSDT", run(self.repo.positions(1)))     # nothing booked at price 0
        self.fake.trades_have_price = True                           # the price shows up later
        fill = run(self.venue.place_market(1, 1, Order("BBBUSDT", "sell", 100.0, False, cid, 2.0), 0))
        self.assertEqual((fill.qty, fill.price), (100.0, 2.0))
        self.assertEqual(len(self.fake.posted_orders()), 1)

    def test_rules_mark_missing_symbol_untradable(self):
        rules = run(self.venue.rules(["AAAUSDT", "CCCUSDT"]))
        self.assertEqual((rules["AAAUSDT"].step_size, rules["AAAUSDT"].min_notional), (0.001, 5.0))
        self.assertEqual(rules["CCCUSDT"].min_qty, float("inf"))
        with self.assertRaises(FillError):
            run(self.venue.place_market(1, 1, Order("CCCUSDT", "buy", 1.0, False, "c", 1.0), 0))

    def test_fill_deviation_recorded(self):
        run(self.venue.place_market(1, 1, Order("AAAUSDT", "buy", 1.0, False, "d", 9.0), 0))   # 11% od ref
        self.assertEqual(self.venue.deviations[0]["symbol"], "AAAUSDT")

    def test_reconcile_exchange_wins(self):
        self.fake.positions = {"AAAUSDT": [3.0, 11.0], "BBBUSDT": [-50.0, 2.5]}
        self.repo.positions_[1] = {"AAAUSDT": Position("AAAUSDT", 5.0, 10.0, realized_pnl=4.0),
                                   "DDDUSDT": Position("DDDUSDT", 7.0, 1.0)}
        out = run(self.venue.reconcile(1))
        self.assertEqual({d["symbol"] for d in out["differences"]}, {"AAAUSDT", "BBBUSDT", "DDDUSDT"})
        p = self.repo.positions_[1]
        self.assertEqual((p["AAAUSDT"].qty, p["AAAUSDT"].avg_price, p["AAAUSDT"].realized_pnl), (3.0, 11.0, 4.0))
        self.assertEqual((p["BBBUSDT"].qty, p["DDDUSDT"].qty), (-50.0, 0.0))
        self.assertEqual(run(self.venue.reconcile(1))["differences"], [])    # drugi raz: zgodne


class TestTestnetRebalance(unittest.TestCase):
    def setUp(self):
        self.panel = synthetic_panel(days=320)
        t = 300 * 24 - 1
        prices = {s: float(self.panel.fields["close"][t, j]) for j, s in enumerate(SYMBOLS)}
        self.fake = FakeFapi(prices, balance=10_000.0)
        self.repo = MemoryExecRepo()
        self.accounts = MemoryAccounts(exchange="binance_futures_testnet")
        self.outbox = MemoryOutbox()
        self.formulas = FakeFormulas([make_formula(1, "rank(trades)"), make_formula(2, "-rank(returns)")])

    def service(self):
        return ExecutionService(FakePanels(self.panel), self.formulas, self.accounts, self.repo,
                                lambda account, s: BinanceVenue(exchange(self.fake), self.repo, s.execution),
                                outbox=self.outbox)

    def test_rebalance_on_exchange_matches_db_and_uses_exchange_cash(self):
        out = run(self.service().rebalance(dict(self.accounts.account), NOW))
        self.assertEqual(out["status"], "done", out)
        self.assertEqual((out["reconcile_before"], out["reconcile_after"]), (0, 0))
        db = {s: p.qty for s, p in self.repo.positions_[1].items() if abs(p.qty) > 1e-12}
        ex = {s: a for s, (a, _) in self.fake.positions.items()}
        self.assertEqual(db.keys(), ex.keys())
        for s in db:
            self.assertAlmostEqual(db[s], ex[s], places=6)
        self.assertAlmostEqual(self.accounts.account["cash"], self.fake.balance)
        self.assertEqual(out["funding"], 0.0)                         # funding nalicza giełda
        gross = sum(abs(a) * self.fake.prices[s] for s, a in ex.items()) / 10_000
        self.assertLessEqual(gross, 2 * 0.95 + 1e-6)                  # margin cap: dźwignia 2 x bufor

    def test_next_day_reduces_before_increasing(self):
        svc = self.service()
        run(svc.rebalance(dict(self.accounts.account), NOW))
        n = len(self.fake.posted_orders())
        t = 301 * 24 - 1
        self.fake.prices = {s: float(self.panel.fields["close"][t, j]) for j, s in enumerate(SYMBOLS)}
        out = run(svc.rebalance(dict(self.accounts.account), NOW + 24 * 3_600_000))
        self.assertIn(out["status"], ("done", "partial"))
        sent = self.fake.posted_orders()[n:]
        flags = [o.get("reduceOnly") == "true" for o in sent]
        self.assertEqual(flags, sorted(flags, reverse=True))           # wszystkie reduceOnly na początku

    def test_external_change_is_reconciled_before_planning(self):
        svc = self.service()
        run(svc.rebalance(dict(self.accounts.account), NOW))
        sym = next(iter(self.fake.positions))
        self.fake.positions.pop(sym)                                    # ktoś zamknął ręcznie na giełdzie
        out = run(svc.rebalance(dict(self.accounts.account), NOW + 24 * 3_600_000))
        self.assertEqual(out["reconcile_before"], 1)
        self.assertEqual(out["reconcile_after"], 0)
        kinds = [k for k, _, _ in self.accounts.events]
        self.assertIn("reconcile", kinds)
        self.assertNotIn("reconcile.mismatch", [e["topic"] for e in self.outbox.events])

    def test_rejected_order_gives_partial_and_alert(self):
        victim = SYMBOLS[3]
        self.fake.reject[victim] = (-2019, "Margin is insufficient.")
        out = run(self.service().rebalance(dict(self.accounts.account), NOW))
        self.assertEqual(out["status"], "partial")
        self.assertIn("rebalance.failed", [e["topic"] for e in self.outbox.events])
        self.assertNotIn(victim, self.fake.positions)

    def test_settings_leverage_reaches_exchange(self):
        self.accounts.account["risk_json"] = {"leverage": 3}
        run(self.service().rebalance(dict(self.accounts.account), NOW))
        levels = {p["leverage"] for m, path, p in self.fake.calls if path == "/fapi/v1/leverage"}
        self.assertEqual(levels, {"3"})
        gross = sum(abs(a) * self.fake.prices[s] for s, (a, _) in self.fake.positions.items()) / 10_000
        self.assertLessEqual(gross, 2.0 + 1e-6)                          # tu ogranicza max_gross


if __name__ == "__main__":
    unittest.main()
