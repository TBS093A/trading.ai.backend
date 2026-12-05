"""Archiwa Binance Data Vision: klient z cache (src/api), adapter market_data (panel + uniwersum w czasie)
i nocny raport research (src/quant/nightly.py) - na atrapie transportu, bez sieci."""

import io
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path

import numpy as np

from src.api.exchanges.binance_data_vision import Archive, BinanceDataVisionClient, DataVisionError
from src.quant.market_data import HOUR_MS, MarketDataSettings
from src.quant.market_data.adapters.data_vision import (DataVisionHistory, archive_panel, month_label, months,
                                                       parse_bars, parse_funding, universe_members)
from src.quant.market_data.universe import month_start, next_month_start
from src.quant.nightly import markdown, research_report
from src.quant.research import ResearchSettings, Thresholds
from src.quant.research.calibration import MarketSpec, synthetic_market

DAY_MS = 24 * HOUR_MS
KLINE_HEADER = "open_time,open,high,low,close,volume,close_time,quote_volume,count,taker_buy_volume," \
               "taker_buy_quote_volume,ignore"


def zipped(stem: str, text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{stem}.csv", text)
    return buf.getvalue()


class FakeTransport:
    def __init__(self, files):
        self.files = files                     # url suffix -> bytes
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        for suffix, data in self.files.items():
            if url.endswith(suffix):
                return (200, data) if isinstance(data, bytes) else (data, b"")
        return 404, b""


class TestClient(unittest.TestCase):
    def test_download_parse_cache_and_errors(self):
        kline = zipped("BTCUSDT-1h-2025-01", KLINE_HEADER + "\n1735689600000,1,2,0.5,1.5,10,0,15,7,5,7.5,0\n")
        transport = FakeTransport({"BTCUSDT-1h-2025-01.zip": kline, "ETHUSDT-1h-2025-01.zip": b"not a zip",
                                   "XRPUSDT-1h-2025-01.zip": 500})
        with tempfile.TemporaryDirectory() as cache:
            client = BinanceDataVisionClient(Path(cache), transport)
            a = client.monthly("klines", "BTCUSDT", "2025-01")
            self.assertEqual(a.rows, [["1735689600000", "1", "2", "0.5", "1.5", "10", "0", "15", "7", "5", "7.5", "0"]])
            self.assertTrue(a.url.endswith("/klines/BTCUSDT/1h/BTCUSDT-1h-2025-01.zip"))
            self.assertEqual(len(a.sha256), 64)
            again = BinanceDataVisionClient(Path(cache), transport).monthly("klines", "BTCUSDT", "2025-01")
            self.assertEqual(again, a)
            self.assertEqual(len(transport.calls), 1)                 # drugi raz z cache
            self.assertIsNone(client.monthly("funding", "BTCUSDT", "2025-01"))       # 404
            with self.assertRaises(DataVisionError):
                client.monthly("klines", "ETHUSDT", "2025-01")
            self.assertFalse((Path(cache) / "klines/ETHUSDT/1h/ETHUSDT-1h-2025-01.zip").exists())
            with self.assertRaises(DataVisionError):
                client.monthly("klines", "XRPUSDT", "2025-01")
            self.assertEqual(client.downloads, 2)


# ─────────── archiwum z rynku syntetycznego ───────────

class FakeArchive:
    """Archiwa miesięczne z panelu syntetycznego; symbole spoza `listed` nie mają plików (404)."""

    def __init__(self, panel, listed=None):
        self.panel = panel
        self.listed = set(listed or panel.symbols)
        self.requests = []
        self.downloads = 0
        self.labels = np.array([month_label(int(t)) for t in panel.times[::24]]).repeat(24)[:len(panel.times)]

    def monthly(self, kind, symbol, month):
        self.requests.append((kind, symbol, month))
        if symbol not in self.listed or symbol not in self.panel.symbols:
            return None
        j = self.panel.symbols.index(symbol)
        rows_idx = np.flatnonzero(self.labels == month)
        if not len(rows_idx):
            return None
        f = self.panel.fields
        if kind == "klines":
            rows = [[str(int(self.panel.times[i])), *(repr(float(f[k][i, j])) for k in ("open", "high", "low", "close",
                                                                                      "volume")),
                     "0", repr(float(f["quote_volume"][i, j])), str(int(f["trades"][i, j])), "0",
                     repr(float(f["taker_buy_quote_volume"][i, j])), "0"] for i in rows_idx]
        else:
            settle = [i for i in rows_idx if (self.panel.times[i] + HOUR_MS) % (8 * HOUR_MS) == 0]
            rows = [[str(int(self.panel.times[i] + HOUR_MS)), "8", repr(float(f["funding"][i, j]))] for i in settle]
        return Archive(url=f"fake://{kind}/{symbol}/{month}", sha256="0" * 64, rows=rows)


def market(days, assets, seed=1):
    p = synthetic_market(MarketSpec(days=days, assets=assets), seed)
    start = month_start(int(p.times[0]))
    return replace(p, times=p.times - p.times[0] + start)


class TestAdapter(unittest.TestCase):
    def test_parse_rows(self):
        bars = parse_bars("BTCUSDT", [["1735689600000", "1", "2", "0.5", "1.5", "10", "0", "15", "7", "5", "7.5", "0"]])
        self.assertEqual((bars[0].close, bars[0].quote_volume, bars[0].trades, bars[0].taker_buy_quote_volume),
                         (1.5, 15.0, 7, 7.5))
        self.assertEqual(parse_funding("BTCUSDT", [["1735689600009", "8", "0.0001"]])[0].rate, 0.0001)

    def test_months(self):
        jan = month_start(1735689600000)
        self.assertEqual([month_label(m) for m in months(jan + DAY_MS, next_month_start(next_month_start(jan)))],
                         ["2025-01", "2025-02", "2025-03"])

    def test_universe_in_time_by_volume(self):
        p = market(100, 8)
        archive = FakeArchive(p, listed=p.symbols[:7])                 # ostatni kandydat nie ma archiwów
        history = DataVisionHistory(archive)
        settings = MarketDataSettings(universe_size=5)
        start, end = int(p.times[0]), int(p.times[-1])
        panel, members, sources = archive_panel(history, p.symbols, start, end, settings)
        self.assertEqual(len(sources), 2 * 7 * len(months(start, end)))
        snaps = sorted({m.snapshot_time for m in members})
        self.assertEqual(snaps[0], next_month_start(start))
        self.assertTrue(all(len([m for m in members if m.snapshot_time == t]) == 5 for t in snaps))
        self.assertNotIn(p.symbols[-1], panel.symbols)
        # przed pierwszym snapshotem uniwersum puste, potem 5 kontraktów
        first = int(np.searchsorted(panel.times, snaps[0]))
        self.assertFalse(panel.universe[:first].any())
        self.assertTrue((panel.universe[first:].sum(axis=1) == 5).all())
        # ranking: wolumen z okna przed snapshotem (quote_volume malejący z indeksem kolumny w syntetyku)
        direct = universe_members(history.load(p.symbols, start, end)[0], start, end, settings)
        self.assertEqual(direct, members)


class TestNightlyReport(unittest.TestCase):
    def test_report_hides_holdout_and_runs_the_sieve(self):
        p = market(15 * 31, 12, seed=5)
        archive = FakeArchive(p)
        # bez neutralizacji faktorów (szybciej; potok z faktorami testują test_quant_lookahead / golden)
        settings = ResearchSettings(thresholds=replace(Thresholds(), min_periods=60), neutralize=())
        # panel 2020-01-01 - 2021-04-09; ostatni pełny opublikowany miesiąc: 2021-03
        now = int(p.times[-1]) + 3 * DAY_MS
        report = research_report(DataVisionHistory(archive), now, p.symbols, months=13, random_n=4, seed=1,
                                 settings=settings, market=MarketDataSettings(universe_size=10))
        self.assertEqual((report["data"]["first_month"], report["data"]["last_month"]), ("2020-03", "2021-03"))
        holdout_from = report["periods"]["holdout_hidden_from"]
        self.assertEqual(holdout_from, "2021-01-01")                  # as_of 2021-04-01 - 90 dni
        # poza sondą BTC (latest_month) nic z HOLDOUT (2021-01..03) nie jest pobierane
        loaded = {m for k, s, m in archive.requests if not (k == "klines" and s == "BTCUSDT" and m == "2021-03")}
        self.assertEqual(max(loaded), "2020-12")
        self.assertEqual(sum(report["summary"]["baseline"].values()), 17)
        self.assertEqual(sum(report["summary"]["random"].values()), 4)
        # DSR całej paczki z jednego zbioru prób (#35): każdy oceniony wzór ma to samo N
        n = report["deflated_sharpe"]["n_trials"]
        self.assertGreaterEqual(n, 17)
        self.assertEqual({r["dev"]["n_trials"] for r in report["results"] if r["dev"] and "n_trials" in r["dev"]},
                         {n})
        # snapshoty 2020-04 .. 2020-12 (pierwszy miesiąc to okno rankingu, panel kończy się przed HOLDOUT)
        self.assertEqual(list(report["universe"]), [f"2020-{m:02d}" for m in range(4, 13)])
        dev_end = report["periods"]["dev"][1]
        self.assertLess(dev_end, holdout_from)
        for r in report["results"]:
            self.assertNotIn("holdout", r)
        md = markdown(report)
        self.assertIn("HOLDOUT from", md)
        self.assertIn("| Baseline |", md)


if __name__ == "__main__":
    unittest.main()
