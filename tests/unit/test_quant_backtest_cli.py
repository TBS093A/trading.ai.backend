import csv
import json
import tempfile
import unittest
from argparse import Namespace
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np

from src.quant.market_data import HOUR_MS, MarketDataError, Panel
from src.quant.market_data.archive import _read_archive, month_time
from src.quant.research import BacktestSettings, Period
from src.quant.research.cli import backtest_period, parse_symbols, run


SYMBOLS = ("ADAUSDT", "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")


def _panel(start, end):
    times = np.arange(start, end, HOUR_MS)
    slopes = np.arange(5) * 0.0001
    prices = 100 * (1 + slopes) ** np.arange(len(times))[:, None]
    return Panel(times, SYMBOLS, {"open": prices, "close": prices, "funding": np.zeros_like(prices)},
                 np.ones_like(prices, dtype=bool))


class TestBacktestCLI(unittest.TestCase):
    def test_exact_folds_do_not_use_the_next_windows_prices(self):
        day = 24 * HOUR_MS
        panel = _panel(0, 6 * day)
        scores = np.broadcast_to(np.arange(5), panel.shape)
        first = backtest_period(scores, panel, Period("dev", day, 3 * day), BacktestSettings())
        second = backtest_period(scores, panel, Period("validation", 3 * day, 6 * day), BacktestSettings())
        self.assertEqual(list(first.times), [day])
        self.assertEqual(list(second.times), [3 * day, 4 * day])
        self.assertGreater(first.turnover[0], 0)
        self.assertGreater(second.turnover[0], 0)
        self.assertTrue(np.isnan(first.decay[72]).all())

    def test_reports_include_archive_identity_and_daily_returns(self):
        with tempfile.TemporaryDirectory() as output:
            args = Namespace(symbols=",".join(SYMBOLS), months=1, random_count=0, fee_bps=5, slippage_bps=2,
                             formula="rank(returns)", end_month="2025-01", output=Path(output), revision="abc")

            def dataset(symbols, start, end):
                self.assertEqual(symbols, SYMBOLS)
                self.assertLess(start, month_time(date(2025, 1, 1)))
                return _panel(start, end), [{"url": "fixture", "sha256": "test"}]

            with patch("src.quant.research.cli.archive_panel", side_effect=dataset):
                run(args)
            report = json.loads((args.output / "report.json").read_text())
            self.assertEqual(report["revision"], "abc")
            self.assertEqual(report["archive_files"][0]["sha256"], "test")
            result, = report["results"]
            self.assertEqual(result["period"], "full")
            with (args.output / "returns.csv").open(newline="") as handle:
                returns = list(csv.DictReader(handle))
            self.assertEqual(len(returns), result["metrics"]["n_periods"])
            self.assertEqual(returns[0]["fingerprint"], result["fingerprint"])
            self.assertAlmostEqual(float(returns[-1]["equity"]) - 1, result["metrics"]["total_return"])
            self.assertIn("History is too short", (args.output / "report.md").read_text())

    def test_rejects_malformed_and_duplicate_symbols(self):
        for raw in (",".join((*SYMBOLS, "BTCUSDT")), ",".join((*SYMBOLS[:-1], "../XRPUSDT"))):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_symbols(raw)

    def test_missing_candles_are_not_silently_accepted(self):
        month = date(2025, 1, 1)
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr("BTCUSDT-1h-2025-01.csv",
                             f"{month_time(month)},100,100,100,100,1,0,100,1,1,100,0\n")
        with patch("src.quant.market_data.archive.urlopen", return_value=BytesIO(data.getvalue())):
            with self.assertRaisesRegex(MarketDataError, "Incomplete or duplicated hourly candles"):
                _read_archive("klines", "BTCUSDT", month)
