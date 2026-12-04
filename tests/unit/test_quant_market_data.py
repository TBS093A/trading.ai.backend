"""
Unit testy src/quant/market_data (faza F0) - bez bazy i sieci: atrapa HTTP Binance /fapi (kontrakty,
ticker, świece z bieżącą niezamkniętą świecą, funding, limity zapytań) i repozytorium w pamięci.

Sprawdzają: parsowanie odpowiedzi Binance, wybór śledzonych kontraktów, przyrostowy sync bez
niezamkniętej świecy, budżet zapytań i kolejność, limit zapytań giełdy, przyczynowość uniwersum
(tylko świece sprzed snapshotu) i panelu (funding znany dopiero przy zamknięciu świecy).
"""

import asyncio
import unittest
from datetime import datetime, timezone
from typing import Dict, List, Tuple
from urllib.parse import parse_qsl, urlsplit

import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import controller_rest_domain_quant as quant_api
from src.auth import require_admin, require_auth
from src.quant.market_data import (HOUR_MS, Bar, Contract, FundingRate, MarketDataError, MarketDataService,
                                   MarketDataSettings, Panel, RateLimited, UniverseMember, build_panel,
                                   last_closed_open_time, settlement_rates)
from src.quant.market_data.panel import funding_events
from src.api.exchanges.binance_futures import BinanceFuturesClient
from src.quant.market_data.adapters.binance_fapi import BinanceFapiClient
from src.quant.market_data.universe import (month_start, next_month_start, select_members, snapshot_times,
                                            window_bounds)


def ms(*args) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp() * 1000)


NOW = ms(2026, 3, 10, 12, 30)
DAY = 24 * HOUR_MS
FUNDING_STEP = 8 * HOUR_MS


def run(coro):
    return asyncio.run(coro)


async def no_sleep(_):
    return None


class FakeFapi:
    """Atrapa publicznego /fapi. Każdy kontrakt ma świece co godzinę od listingu do bieżącej
    (niezamkniętej) świecy włącznie i funding co 8h."""

    def __init__(self, now=NOW):
        self.now = now
        # symbol: (base, status, contractType, listing_ms, quote_volume na świecę, wolumen 24h)
        self.contracts = {
            "BTCUSDT": ("BTC", "TRADING", "PERPETUAL", ms(2020, 1, 1), 1000.0, 9e9),
            "ETHUSDT": ("ETH", "TRADING", "PERPETUAL", ms(2020, 1, 1), 500.0, 5e9),
            "SOLUSDT": ("SOL", "TRADING", "PERPETUAL", ms(2020, 1, 1), 300.0, 3e9),
            "NEWUSDT": ("NEW", "TRADING", "PERPETUAL", NOW - 2 * DAY, 9000.0, 1e9),
            "USDCUSDT": ("USDC", "TRADING", "PERPETUAL", ms(2020, 1, 1), 50.0, 8e9),
            "OLDUSDT": ("OLD", "SETTLING", "PERPETUAL", ms(2020, 1, 1), 10.0, 7e9),
            "BTCUSDT_260327": ("BTC", "TRADING", "CURRENT_QUARTER", ms(2025, 12, 1), 10.0, 6e9),
            "BTCUSDC": ("BTC", "TRADING", "PERPETUAL", ms(2020, 1, 1), 10.0, 6e9),
        }
        self.calls: List[Tuple[str, Dict[str, str]]] = []
        self.rate_limit_after = None       # po tylu zapytaniach -> 429
        self.fail_symbols = set()          # klines dla tych symboli -> błąd -1121

    def _contract_json(self, symbol):
        base, status, ctype, listing, _, _ = self.contracts[symbol]
        quote = "USDC" if symbol.endswith("USDC") else "USDT"
        return {"symbol": symbol, "baseAsset": base, "quoteAsset": quote, "status": status,
                "contractType": ctype, "onboardDate": listing}

    async def __call__(self, method, url, headers):
        assert method == "GET" and not headers        # tylko publiczne, niepodpisane zapytania
        parts = urlsplit(url)
        params = dict(parse_qsl(parts.query))
        self.calls.append((parts.path, params))
        if self.rate_limit_after is not None and len(self.calls) > self.rate_limit_after:
            return 429, {"code": -1003, "msg": "Too many requests"}
        if parts.path == "/fapi/v1/exchangeInfo":
            return 200, {"symbols": [self._contract_json(s) for s in self.contracts]}
        if parts.path == "/fapi/v1/ticker/24hr":
            return 200, [{"symbol": s, "quoteVolume": str(c[5])} for s, c in self.contracts.items()]
        if parts.path == "/fapi/v1/klines":
            symbol = params["symbol"]
            if symbol in self.fail_symbols:
                return 400, {"code": -1121, "msg": "Invalid symbol."}
            listing, qv = self.contracts[symbol][3], self.contracts[symbol][4]
            current_open = (self.now // HOUR_MS) * HOUR_MS
            t = max(int(params["startTime"]), (listing // HOUR_MS) * HOUR_MS)
            t = -(-t // HOUR_MS) * HOUR_MS
            end, limit = int(params["endTime"]), int(params["limit"])
            out = []
            while t <= min(end, current_open) and len(out) < limit:
                p = 100.0 + (t // HOUR_MS) % 50
                out.append([t, str(p), str(p + 1), str(p - 1), str(p + 0.5), "10", t + HOUR_MS - 1,
                            str(qv), 42, "5", str(qv / 2), "0"])
                t += HOUR_MS
            return 200, out
        if parts.path == "/fapi/v1/fundingRate":
            symbol = params["symbol"]
            listing = self.contracts[symbol][3]
            t = max(int(params["startTime"]), listing)
            t = -(-t // FUNDING_STEP) * FUNDING_STEP
            end, limit = min(int(params["endTime"]), self.now), int(params["limit"])
            out = []
            while t <= end and len(out) < limit:
                out.append({"symbol": symbol, "fundingTime": t, "fundingRate": "0.0001"})
                t += FUNDING_STEP
            return 200, out
        return 404, {"code": -1, "msg": "not found"}

    def klines_calls(self):
        return [p for path, p in self.calls if path == "/fapi/v1/klines"]


class MemoryRepo:
    """Repozytorium market_data w pamięci (ten sam kontrakt co QuantMarketDataTable)."""

    def __init__(self):
        self.contracts_by_symbol: Dict[str, Contract] = {}
        self.tracked = set()
        self.bar_rows: Dict[Tuple[str, int], Bar] = {}
        self.funding_rows: Dict[Tuple[str, int], FundingRate] = {}
        self.universe: List[UniverseMember] = []

    async def upsert_contracts(self, contracts):
        for c in contracts:
            self.contracts_by_symbol[c.symbol] = c

    async def contracts(self):
        return list(self.contracts_by_symbol.values())

    async def tracked_symbols(self):
        return sorted(s for s in self.tracked if self.contracts_by_symbol[s].status == "TRADING")

    async def set_tracked(self, symbols):
        self.tracked |= set(symbols)

    async def last_bar_times(self):
        out = {}
        for (s, t) in self.bar_rows:
            out[s] = max(out.get(s, t), t)
        return out

    async def upsert_bars(self, bars):
        for b in bars:
            self.bar_rows[(b.symbol, b.open_time)] = b

    async def last_funding_times(self):
        out = {}
        for (s, t) in self.funding_rows:
            out[s] = max(out.get(s, t), t)
        return out

    async def upsert_funding(self, rates):
        for f in rates:
            self.funding_rows[(f.symbol, f.funding_time)] = f

    async def first_bar_time(self):
        return min((t for _, t in self.bar_rows), default=None)

    async def quote_volume_stats(self, start, end):
        out = {}
        for (s, t), b in self.bar_rows.items():
            if start <= t < end:
                vol, n = out.get(s, (0.0, 0))
                out[s] = (vol + b.quote_volume, n + 1)
        return out

    async def replace_universe(self, members):
        self.universe = list(members)

    async def universe_snapshots(self, start, end):
        before = [m.snapshot_time for m in self.universe if m.snapshot_time <= start]
        lo = max(before) if before else start
        return sorted((m for m in self.universe if lo <= m.snapshot_time <= end),
                      key=lambda m: (m.snapshot_time, m.rank))

    async def bars(self, symbols, start, end):
        return [b for (s, t), b in sorted(self.bar_rows.items()) if s in symbols and start <= t <= end]

    async def funding(self, symbols, start, end):
        return [f for (s, t), f in sorted(self.funding_rows.items()) if s in symbols and start <= t <= end]


def settings(**kw) -> MarketDataSettings:
    base = dict(tracked_symbols=3, backfill_days=3, max_requests_per_run=1000, request_pause_s=0)
    base.update(kw)
    return MarketDataSettings(**base)


def fapi_client(fapi, base_url="https://fapi.test") -> BinanceFapiClient:
    """Adapter market_data nad wspólnym klientem z src/api (tryb publiczny) i atrapą giełdy."""
    return BinanceFapiClient(BinanceFuturesClient.public(base_url, fapi))


def service(fapi=None, repo=None, **kw):
    fapi = fapi or FakeFapi()
    repo = repo or MemoryRepo()
    svc = MarketDataService(fapi_client(fapi), repo, settings(**kw), sleep=no_sleep)
    return svc, fapi, repo


class TestBinanceFapiClient(unittest.TestCase):
    def setUp(self):
        self.fapi = FakeFapi()
        self.client = fapi_client(self.fapi, "https://fapi.test/")

    def test_perpetual_contracts_filters_type_and_quote(self):
        symbols = {c.symbol for c in run(self.client.perpetual_contracts("USDT"))}
        self.assertIn("BTCUSDT", symbols)
        self.assertIn("OLDUSDT", symbols)              # status filtruje serwis, nie klient
        self.assertNotIn("BTCUSDT_260327", symbols)    # kontrakt kwartalny
        self.assertNotIn("BTCUSDC", symbols)           # inna waluta kwotowania

    def test_klines_are_parsed_and_clipped_to_range(self):
        start = ms(2026, 3, 1)
        bars = run(self.client.klines("BTCUSDT", start, start + 5 * HOUR_MS, 1000))
        self.assertEqual([b.open_time for b in bars], [start + i * HOUR_MS for i in range(6)])
        b = bars[0]
        self.assertIsInstance(b.close, float)
        self.assertEqual(b.trades, 42)
        self.assertEqual(b.quote_volume, 1000.0)
        self.assertEqual(b.taker_buy_quote_volume, 500.0)
        path, params = self.fapi.calls[-1]
        self.assertEqual((path, params["interval"], params["limit"]), ("/fapi/v1/klines", "1h", "1000"))

    def test_klines_limit_is_capped(self):
        run(self.client.klines("BTCUSDT", ms(2026, 3, 1), ms(2026, 3, 2), 5000))
        self.assertEqual(self.fapi.calls[-1][1]["limit"], "1000")

    def test_funding_rates(self):
        rates = run(self.client.funding_rates("BTCUSDT", ms(2026, 3, 1), ms(2026, 3, 2), 1000))
        self.assertEqual([r.funding_time for r in rates], [ms(2026, 3, 1, h) for h in (0, 8, 16)] + [ms(2026, 3, 2)])
        self.assertAlmostEqual(rates[0].rate, 0.0001)

    def test_rate_limit_and_errors(self):
        self.fapi.rate_limit_after = 0
        with self.assertRaises(RateLimited):
            run(self.client.quote_volumes_24h())
        self.fapi.rate_limit_after = None
        self.fapi.fail_symbols.add("BTCUSDT")
        with self.assertRaises(MarketDataError) as ctx:
            run(self.client.klines("BTCUSDT", ms(2026, 3, 1), ms(2026, 3, 2), 10))
        self.assertNotIsInstance(ctx.exception, RateLimited)

    def test_public_client_never_signs(self):
        public = BinanceFuturesClient.public("https://fapi.test", self.fapi)
        with self.assertRaises(ValueError):
            run(public.request("GET", "/fapi/v2/balance"))
        self.assertNotIn("***", repr(public))          # brak klucza, nie zamaskowany klucz


class TestMarketDataSync(unittest.TestCase):
    def test_tracks_top_trading_non_stable_perpetuals(self):
        svc, _, repo = service()
        report = run(svc.sync(NOW))
        # USDC (stablecoin), OLD (SETTLING), kwartalny i USDC-margined odpadają; top 3 wg wolumenu 24h
        self.assertEqual(sorted(repo.tracked), ["BTCUSDT", "ETHUSDT", "SOLUSDT"])
        self.assertEqual(sorted(report.newly_tracked), ["BTCUSDT", "ETHUSDT", "SOLUSDT"])
        self.assertIsNone(report.stopped)

    def test_backfill_ends_at_last_closed_bar(self):
        svc, _, repo = service()
        run(svc.sync(NOW))
        last_closed = last_closed_open_time(NOW)
        times = sorted(t for s, t in repo.bar_rows if s == "BTCUSDT")
        self.assertEqual(times[-1], last_closed)                      # bez bieżącej, niezamkniętej świecy
        self.assertEqual(times[0], last_closed - 3 * DAY)
        self.assertEqual(len(times), 3 * 24 + 1)

    def test_second_run_is_incremental(self):
        svc, fapi, repo = service()
        run(svc.sync(NOW))
        before = len(repo.bar_rows)
        fapi.calls.clear()
        fapi.now = NOW + 2 * HOUR_MS
        report = run(svc.sync(NOW + 2 * HOUR_MS))
        self.assertEqual(len(fapi.klines_calls()), 3)                  # jedno zapytanie na kontrakt
        self.assertEqual(report.bars, 3 * 2)
        self.assertEqual(len(repo.bar_rows), before + 6)
        for params in fapi.klines_calls():
            self.assertEqual(int(params["startTime"]), last_closed_open_time(NOW) + HOUR_MS)

    def test_paging_over_long_backfill(self):
        svc, fapi, repo = service(tracked_symbols=1, backfill_days=50)
        run(svc.sync(NOW))
        self.assertEqual(len(fapi.klines_calls()), 2)                  # 1201 świec = 1000 + 201
        self.assertEqual(sum(1 for s, _ in repo.bar_rows if s == "BTCUSDT"), 50 * 24 + 1)

    def test_funding_synced_incrementally(self):
        svc, fapi, repo = service(tracked_symbols=1)
        run(svc.sync(NOW))
        first = len(repo.funding_rows)
        self.assertGreater(first, 0)
        fapi.calls.clear()
        fapi.now = NOW + DAY
        run(svc.sync(NOW + DAY))
        self.assertEqual(len(repo.funding_rows), first + 3)
        starts = [int(p["startTime"]) for path, p in fapi.calls if path == "/fapi/v1/fundingRate"]
        self.assertEqual(starts, [max(t for _, t in repo.funding_rows) - 3 * FUNDING_STEP + 1])

    def test_budget_stops_run_and_up_to_date_symbols_go_first(self):
        # 1201 świec na kontrakt = 2 strony; budżet 6 = katalog (2) + 2 kontrakty
        svc, fapi, repo = service(backfill_days=50, max_requests_per_run=6)
        report = run(svc.sync(NOW))
        self.assertEqual(report.stopped, "budget")
        self.assertEqual(report.requests, 6)
        self.assertEqual(report.symbols_pending, 1)
        self.assertEqual(len({s for s, _ in repo.bar_rows}), 2)
        # kolejne przebiegi kończą backfill świec i fundingu; aktualne kontrakty nie zużywają budżetu na świece
        for _ in range(3):
            report = run(svc.sync(NOW))
        self.assertIsNone(report.stopped)
        fapi.now = NOW + HOUR_MS
        fapi.calls.clear()
        run(svc.sync(NOW + HOUR_MS))
        self.assertEqual(len(fapi.klines_calls()), 3)
        self.assertEqual(len({s for s, _ in repo.bar_rows}), 3)

    def test_rate_limited_stops_without_error(self):
        svc, fapi, _ = service()
        fapi.rate_limit_after = 3
        report = run(svc.sync(NOW))
        self.assertEqual(report.stopped, "rate_limited")
        self.assertEqual(report.errors, {})

    def test_symbol_error_does_not_stop_others(self):
        svc, fapi, repo = service()
        fapi.fail_symbols.add("ETHUSDT")
        report = run(svc.sync(NOW))
        self.assertIn("ETHUSDT", report.errors)
        self.assertEqual({s for s, _ in repo.bar_rows}, {"BTCUSDT", "SOLUSDT"})

    def test_tracked_contract_stays_tracked(self):
        svc, fapi, repo = service()
        run(svc.sync(NOW))
        c = fapi.contracts["SOLUSDT"]
        fapi.contracts["SOLUSDT"] = c[:5] + (1.0,)                     # wypada z top 3 wg wolumenu 24h
        report = run(svc.sync(NOW))
        self.assertIn("SOLUSDT", repo.tracked)
        self.assertEqual(report.newly_tracked, ["NEWUSDT"])
        self.assertEqual(report.tracked, 4)

    def test_delisted_contract_is_not_synced(self):
        svc, fapi, repo = service()
        run(svc.sync(NOW))
        c = fapi.contracts["SOLUSDT"]
        fapi.contracts["SOLUSDT"] = (c[0], "SETTLING") + c[2:]
        fapi.calls.clear()
        run(svc.sync(NOW))
        self.assertNotIn("SOLUSDT", {p["symbol"] for p in fapi.klines_calls()})


class TestUniverse(unittest.TestCase):
    def test_month_helpers(self):
        self.assertEqual(month_start(ms(2025, 12, 31, 23)), ms(2025, 12, 1))
        self.assertEqual(next_month_start(ms(2025, 12, 15)), ms(2026, 1, 1))
        self.assertEqual(snapshot_times(ms(2025, 11, 20), ms(2026, 2, 1)),
                         [ms(2025, 12, 1), ms(2026, 1, 1), ms(2026, 2, 1)])
        self.assertEqual(window_bounds(ms(2026, 2, 1), 30), (ms(2026, 2, 1) - 30 * DAY, ms(2026, 2, 1)))

    def test_select_members(self):
        stats = {"A": (100.0, 720), "B": (300.0, 720), "C": (300.0, 720), "D": (999.0, 100),
                 "E": (50.0, 700), "USDC": (5000.0, 720), "Z": (0.0, 720)}
        members = select_members(7, stats, size=3, window_hours=720, min_coverage=0.9, excluded={"USDC"})
        # D: za mało świec (świeży listing); USDC wykluczony; remis B/C alfabetycznie; Z bez wolumenu
        self.assertEqual([(m.symbol, m.rank) for m in members], [("B", 1), ("C", 2), ("A", 3)])
        self.assertTrue(all(m.snapshot_time == 7 for m in members))

    def test_rebuild_uses_only_bars_before_snapshot(self):
        svc, _, repo = service(universe_size=1, universe_lookback_days=2)
        snap = ms(2026, 2, 1)
        for t in range(snap - 2 * DAY, snap + 2 * DAY, HOUR_MS):
            # BBB ma ogromny wolumen dopiero od snapshotu - nie może wygrać rankingu z 1 lutego
            for sym, vol in (("AAA", 10.0), ("BBB", 1.0 if t < snap else 1e9)):
                repo.bar_rows[(sym, t)] = Bar(sym, t, 1, 1, 1, 1, 1, vol, 1, 1)
        result = run(svc.rebuild_universe(ms(2026, 2, 3)))
        self.assertEqual(result["snapshots"], 1)
        self.assertEqual([(m.snapshot_time, m.symbol) for m in repo.universe], [(snap, "AAA")])

    def test_rebuild_excludes_stablecoins_and_is_idempotent(self):
        svc, _, repo = service(universe_size=5, universe_lookback_days=2)
        repo.contracts_by_symbol["USDCUSDT"] = Contract("USDCUSDT", "USDC", "USDT", "TRADING", None)
        snap = ms(2026, 2, 1)
        for t in range(snap - 2 * DAY, snap, HOUR_MS):
            for sym in ("AAA", "USDCUSDT"):
                repo.bar_rows[(sym, t)] = Bar(sym, t, 1, 1, 1, 1, 1, 10.0, 1, 1)
        first = run(svc.rebuild_universe(ms(2026, 2, 3)))
        members = list(repo.universe)
        second = run(svc.rebuild_universe(ms(2026, 2, 3)))
        self.assertEqual(first, second)
        self.assertEqual(repo.universe, members)
        self.assertEqual([m.symbol for m in members], ["AAA"])

    def test_empty_repo(self):
        svc, _, repo = service()
        self.assertEqual(run(svc.rebuild_universe(NOW)), {"snapshots": 0, "members": 0})

    def test_universe_at(self):
        svc, _, repo = service()
        repo.universe = [UniverseMember(ms(2026, 1, 1), "AAA", 1, 1.0), UniverseMember(ms(2026, 2, 1), "BBB", 1, 1.0)]
        self.assertEqual([m["symbol"] for m in run(svc.universe_at(ms(2026, 1, 20)))], ["AAA"])
        self.assertEqual([m["symbol"] for m in run(svc.universe_at(ms(2026, 2, 1)))], ["BBB"])
        self.assertEqual(run(svc.universe_at(ms(2025, 12, 1))), [])


class TestPanel(unittest.TestCase):
    def setUp(self):
        self.start = ms(2026, 1, 31, 22)
        self.end = ms(2026, 2, 1, 9)
        self.bars = [Bar(s, t, 1, 2, 0.5, 1.5, 10, 100 + i, 3, 40)
                     for i, t in enumerate(range(self.start, self.end + HOUR_MS, HOUR_MS))
                     for s in ("AAA", "BBB") if not (s == "BBB" and t == ms(2026, 2, 1, 3))]
        self.funding = [FundingRate("AAA", ms(2026, 1, 31, 16), 0.01), FundingRate("AAA", ms(2026, 2, 1, 8), 0.02)]
        self.snaps = [UniverseMember(ms(2026, 1, 1), "AAA", 1, 1.0),
                      UniverseMember(ms(2026, 2, 1), "AAA", 1, 1.0), UniverseMember(ms(2026, 2, 1), "BBB", 2, 1.0)]

    def panel(self):
        return build_panel(self.start, self.end, ["AAA", "BBB"], self.bars, self.funding, self.snaps)

    def row(self, t):
        return (t - self.start) // HOUR_MS

    def test_shape_and_values(self):
        p = self.panel()
        self.assertEqual(p.shape, (12, 2))
        self.assertEqual(p.fields["close"][0, 0], 1.5)
        self.assertEqual(p.fields["quote_volume"][self.row(ms(2026, 2, 1, 0)), 0], 102)

    def test_missing_bar_is_nan(self):
        p = self.panel()
        self.assertTrue(np.isnan(p.fields["close"][self.row(ms(2026, 2, 1, 3)), 1]))
        self.assertFalse(np.isnan(p.fields["close"][self.row(ms(2026, 2, 1, 4)), 1]))

    def test_funding_known_only_after_settlement(self):
        f = self.panel().fields["funding"]
        self.assertEqual(f[self.row(ms(2026, 2, 1, 6)), 0], 0.01)      # świeca 06-07: stara stawka
        self.assertEqual(f[self.row(ms(2026, 2, 1, 7)), 0], 0.02)      # zamknięcie 08:00 = rozliczenie
        self.assertTrue(np.all(np.isnan(f[:, 1])))                     # BBB bez fundingu

    def test_settlements_are_real_events(self):
        """funding_settled: stawka tylko w świecy, w której nastąpiło rozliczenie - dowolny interwał."""
        times = self.panel().times
        events = [FundingRate("AAA", ms(2026, 2, 1, 4), 0.003),        # interwał 4 h
                  FundingRate("BBB", ms(2026, 2, 1, 1), 0.001),        # interwał 1 h
                  FundingRate("BBB", ms(2026, 2, 1, 2), -0.002)]
        settled = funding_events(times, ("AAA", "BBB"), events)
        self.assertEqual(settled[self.row(ms(2026, 2, 1, 3)), 0], 0.003)   # świeca 03-04 zamyka się o 04:00
        self.assertEqual(settled[self.row(ms(2026, 2, 1, 0)), 1], 0.001)
        self.assertEqual(settled[self.row(ms(2026, 2, 1, 1)), 1], -0.002)
        self.assertEqual(int((~np.isnan(settled)).sum()), 3)
        rates = settlement_rates(Panel(times, ("AAA", "BBB"), {"funding_settled": settled}, self.panel().universe))
        self.assertAlmostEqual(float(rates.sum()), 0.002)                 # 0 poza rozliczeniami

    def test_universe_mask_switches_at_snapshot(self):
        u = self.panel().universe
        self.assertEqual(u[self.row(ms(2026, 1, 31, 23))].tolist(), [True, False])
        self.assertEqual(u[self.row(ms(2026, 2, 1, 0))].tolist(), [True, True])

    def test_future_data_does_not_change_past_rows(self):
        base = self.panel()
        cut = ms(2026, 2, 1, 4)
        noisy = [Bar(b.symbol, b.open_time, *(np.random.rand(8) * 1000)) if b.open_time > cut else b for b in self.bars]
        noisy_funding = self.funding[:1] + [FundingRate("AAA", ms(2026, 2, 1, 8), 9.9)]
        other = build_panel(self.start, self.end, ["AAA", "BBB"], noisy, noisy_funding, self.snaps)
        rows = slice(0, self.row(cut) + 1)
        for name, values in base.fields.items():
            np.testing.assert_array_equal(values[rows], other.fields[name][rows])

    def test_service_panel_defaults_to_universe_symbols(self):
        svc, _, repo = service()
        for b in self.bars:
            repo.bar_rows[(b.symbol, b.open_time)] = b
        for f in self.funding:
            repo.funding_rows[(f.symbol, f.funding_time)] = f
        repo.universe = list(self.snaps)
        p = run(svc.panel(self.start, self.end))
        self.assertEqual(p.symbols, ("AAA", "BBB"))
        self.assertEqual(p.fields["funding"][self.row(ms(2026, 1, 31, 22)), 0], 0.01)


class FakeQuantService:
    def __init__(self):
        self.repo = self
        self.settings = settings()

    async def status(self):
        return [{"symbol": "BTCUSDT", "status": "TRADING", "tracked": True, "first_bar": 1, "last_bar": 2,
                 "bars": 2, "last_funding": 3},
                {"symbol": "OLDUSDT", "status": "SETTLING", "tracked": False, "first_bar": None, "last_bar": None,
                 "bars": None, "last_funding": None}]

    async def universe_at(self, at_ms):
        return [{"snapshot_time": ms(2026, 3, 1), "symbol": "BTCUSDT", "rank": 1, "quote_volume": 5.0}]


class TestQuantApi(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(quant_api.router, prefix=quant_api.PREFIX)
        app.dependency_overrides[require_auth] = lambda: None
        app.dependency_overrides[require_admin] = lambda: None
        app.dependency_overrides[quant_api.get_market_data] = FakeQuantService
        self.client = TestClient(app)
        self.enqueued = []
        self._orig = quant_api._enqueue
        quant_api._enqueue = lambda name: self.enqueued.append(name) or f"task-{name}"

    def tearDown(self):
        quant_api._enqueue = self._orig

    def test_status(self):
        body = self.client.get("/quant/market-data/status").json()
        self.assertEqual((body["tracked"], body["bars"]), (1, 2))
        self.assertEqual(body["settings"]["universe_size"], 30)

    def test_universe(self):
        body = self.client.get("/quant/universe", params={"at": ms(2026, 3, 5)}).json()
        self.assertEqual(body["snapshot_time"], ms(2026, 3, 1))
        self.assertEqual(body["members"][0]["symbol"], "BTCUSDT")

    def test_enqueue_endpoints(self):
        self.assertEqual(self.client.post("/quant/market-data/sync").json(), {"task_id": "task-sync"})
        self.assertEqual(self.client.post("/quant/universe/rebuild").json(), {"task_id": "task-universe"})
        self.assertEqual(self.enqueued, ["sync", "universe"])


class TestSettings(unittest.TestCase):
    def test_from_env(self):
        s = MarketDataSettings.from_env({"QUANT_UNIVERSE_SIZE": "20", "QUANT_FAPI_BASE_URL": "https://x",
                                         "QUANT_SYNC_MAX_REQUESTS": ""})
        self.assertEqual((s.universe_size, s.base_url, s.max_requests_per_run), (20, "https://x", 600))


if __name__ == "__main__":
    unittest.main()
