"""
Unit testy limitów yfinance w yahoofinance._get_klines i KlinesSource: intraday tylko z ostatnich
N dni (1h - 730), interwały nieobsługiwane przez yfinance (4h, 3d) oraz flaga no_klines w wyniku
backfillu setupów - bez sieci (fake yfinance), bazy i credentiali.
"""

import asyncio
import logging
import unittest
from unittest import mock

import pandas as pd

from src.analysis_services import KlinesSource, ResolvedAsset
from src.analysis_services.setup_tracking_service import SetupTrackingService
from src.api.exchanges.yahoofinance import YahooFinanceAPI

HOUR = 3_600_000
DAY = 24 * HOUR
NOW = int(pd.Timestamp("2026-10-09 12:00", tz="UTC").timestamp() * 1000)


def hourly_history(days):
    """Godzinowe świece z ostatnich `days` dni przed NOW - tyle, ile yfinance jeszcze trzyma."""
    idx = pd.date_range(end=pd.Timestamp(NOW - HOUR, unit="ms", tz="UTC"), periods=days * 24, freq="h")
    return pd.DataFrame({"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 10.0}, index=idx)


def make_api():
    api = YahooFinanceAPI.__new__(YahooFinanceAPI)
    api._now_ms = lambda: NOW
    return api


class FakeYfinance:
    """yf.Ticker: odrzuca 1h starsze niż 730 dni i nieznane interwały jak prawdziwy yfinance."""

    def __init__(self, history):
        self.history_frame = history
        self.calls = []

    def Ticker(self, symbol):
        ticker = mock.MagicMock()
        ticker.history.side_effect = self.history
        return ticker

    def history(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["interval"] not in YahooFinanceAPI._YF_INTERVALS:
            logging.getLogger("yfinance").error(f"Invalid input - interval={kwargs['interval']}")
            return pd.DataFrame()
        start = kwargs.get("start")
        if kwargs["interval"] == "1h" and start and \
                pd.Timestamp(start, tz="UTC") < pd.Timestamp(NOW - 730 * DAY, unit="ms", tz="UTC"):
            logging.getLogger("yfinance").error("1h data not available, must be within the last 730 days")
            return pd.DataFrame()
        return self.history_frame


class TestYahooIntervals(unittest.TestCase):
    def test_supported_intervals(self):
        for iv in ("1h", "1d", "1w", "1M", "3M", "15m"):
            self.assertTrue(YahooFinanceAPI.supports_interval(iv), iv)
        for iv in ("4h", "3d", "12h", "1Y"):
            self.assertFalse(YahooFinanceAPI.supports_interval(iv), iv)

    def test_unsupported_interval_is_skipped_without_calling_yfinance_or_error_log(self):
        fake = FakeYfinance(hourly_history(5))
        with mock.patch("src.api.exchanges.yahoofinance.yf", fake), self.assertNoLogs(level=logging.ERROR):
            self.assertEqual(make_api()._get_klines(base_currency="AAPL", interval="3d",
                                                    start_time=NOW - 300 * DAY, end_time=NOW), [])
        self.assertEqual(fake.calls, [])

    def test_mapped_intervals_reach_yfinance_under_its_names(self):
        fake = FakeYfinance(hourly_history(5))
        with mock.patch("src.api.exchanges.yahoofinance.yf", fake):
            make_api()._get_klines(base_currency="AAPL", interval="3M")
            make_api()._get_klines(base_currency="AAPL", interval="1w")
        self.assertEqual([c["interval"] for c in fake.calls], ["3mo", "1wk"])


class TestYahooIntradayHorizon(unittest.TestCase):
    def fetch(self, fake, **kwargs):
        with mock.patch("src.api.exchanges.yahoofinance.yf", fake):
            return make_api()._get_klines(base_currency="AAPL", quote_currency="USD", interval="1h", **kwargs)

    def test_old_start_is_clamped_to_the_yfinance_window(self):
        fake = FakeYfinance(hourly_history(5))
        klines = self.fetch(fake, start_time=NOW - 1500 * DAY, end_time=NOW, limit=1000)
        self.assertEqual(len(klines), 5 * 24)
        start = pd.Timestamp(fake.calls[0]["start"], tz="UTC")
        self.assertGreaterEqual(start, pd.Timestamp(NOW - 730 * DAY, unit="ms", tz="UTC"))
        self.assertLessEqual(start, pd.Timestamp(NOW - 720 * DAY, unit="ms", tz="UTC"))

    def test_range_entirely_before_the_window_returns_nothing_without_a_request(self):
        fake = FakeYfinance(hourly_history(5))
        self.assertEqual(self.fetch(fake, start_time=NOW - 1500 * DAY, end_time=NOW - 800 * DAY), [])
        self.assertEqual(fake.calls, [])

    def test_daily_start_is_not_clamped(self):
        fake = FakeYfinance(hourly_history(1))
        with mock.patch("src.api.exchanges.yahoofinance.yf", fake):
            make_api()._get_klines(base_currency="AAPL", interval="1d", start_time=NOW - 3000 * DAY, end_time=NOW)
        self.assertEqual(fake.calls[0]["start"],
                         pd.Timestamp(NOW - 3000 * DAY, unit="ms", tz="UTC").strftime("%Y-%m-%d"))


def yahoo_source():
    api = make_api()
    resolved = ResolvedAsset({"id": 1, "asset": "AAPL", "quote": "USD"}, "YAHOO", api)
    facade = mock.MagicMock()
    facade.get_fabric.return_value.get_exchanges_apis.return_value = [api]
    return KlinesSource(facade, mock.MagicMock()), resolved


class TestKlinesSourceYahoo(unittest.TestCase):
    def test_backfill_of_10000_hours_returns_what_yfinance_has(self):
        src, resolved = yahoo_source()
        fake = FakeYfinance(hourly_history(30))
        with mock.patch("src.api.exchanges.yahoofinance.yf", fake):
            klines = src.fetch_range(resolved, "1h", NOW - 10_000 * HOUR * 2, NOW)
        self.assertEqual(len(klines), 30 * 24)

    def test_unsupported_interval_skips_the_api(self):
        src, resolved = yahoo_source()
        fake = FakeYfinance(hourly_history(5))
        with mock.patch("src.api.exchanges.yahoofinance.yf", fake), self.assertNoLogs(level=logging.ERROR):
            self.assertEqual(src.fetch_range(resolved, "3d", NOW - 300 * DAY, NOW), [])
            self.assertEqual(src.fetch_recent(resolved, "4h", NOW - 30 * DAY, NOW, 500), [])
        self.assertEqual(fake.calls, [])


class TestSetupBackfillWithoutKlines(unittest.TestCase):
    def make_service(self, klines):
        db = mock.MagicMock()
        table = db.get_factory.return_value.get_technical_analysis_harmonic_setups_table.return_value
        table.get_oldest_unresolved_x_time = mock.AsyncMock(return_value=None)
        source = mock.MagicMock()
        source.resolve = mock.AsyncMock(return_value=ResolvedAsset({"id": 1, "asset": "AAPL", "quote": "USD"},
                                                                   "YAHOO", object()))
        source.fetch_range.return_value = klines
        return SetupTrackingService(db, source)

    def test_zero_klines_is_flagged(self):
        result = asyncio.run(self.make_service([]).track(1, "1h", 10_000, source="replay"))
        self.assertTrue(result["no_klines"])
        self.assertTrue(result["insufficient_klines"])
        self.assertEqual(result["klines"], 0)

    def test_few_klines_is_insufficient_but_not_empty(self):
        klines = [{"open_time": i * HOUR} for i in range(10)]
        result = asyncio.run(self.make_service(klines).track(1, "1h", 600, source="replay"))
        self.assertFalse(result["no_klines"])
        self.assertTrue(result["insufficient_klines"])

    def test_task_reports_failure_when_no_klines(self):
        from src.celery_tasks import analysis_tasks

        for result, success in (({"klines": 0, "no_klines": True}, False), ({"klines": 500, "saved": 3}, True)):
            with mock.patch.object(analysis_tasks, "run_async_task_safely", return_value=result), \
                    mock.patch.object(analysis_tasks, "TechnicalAnalysis"):
                out = analysis_tasks.track_harmonic_setups_task.run(1, "1h", 10_000, "replay")
            self.assertIs(out["success"], success)
            self.assertEqual(out["result"], result)


if __name__ == "__main__":
    unittest.main()
