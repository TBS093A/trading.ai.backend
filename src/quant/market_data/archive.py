"""Binance Data Vision monthly USDT-M Futures archives for standalone research."""

import csv
import hashlib
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timezone
from itertools import chain
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from .domain import HOUR_MS, Bar, FundingRate, MarketDataError, UniverseMember
from .panel import build_panel

BASE_URL = "https://data.binance.vision/data/futures/um/monthly"


class ArchiveUnavailable(MarketDataError):
    pass


def shift_month(month: date, offset: int) -> date:
    year, index = divmod(month.year * 12 + month.month - 1 + offset, 12)
    return date(year, index + 1, 1)


def month_time(month: date) -> int:
    return int(datetime.combine(month, time.min, timezone.utc).timestamp() * 1000)


def _read_archive(kind, symbol, month):
    suffix = month.isoformat()[:7]
    directory = f"klines/{symbol}/1h" if kind == "klines" else f"fundingRate/{symbol}"
    label = "1h" if kind == "klines" else "fundingRate"
    stem = f"{symbol}-{label}-{suffix}"
    url = f"{BASE_URL}/{directory}/{stem}.zip"
    try:
        with urlopen(url, timeout=30) as response:
            data = response.read()
    except HTTPError as exc:
        if exc.code == 404:
            raise ArchiveUnavailable(f"Archive missing: {url}") from exc
        raise MarketDataError(f"Could not download {url}: HTTP {exc.code}") from exc
    except (OSError, URLError) as exc:
        raise MarketDataError(f"Could not download {url}: {exc}") from exc

    start, end = month_time(month), month_time(shift_month(month, 1))
    try:
        with ZipFile(io.BytesIO(data)) as archive, archive.open(f"{stem}.csv") as member:
            rows = csv.reader(io.TextIOWrapper(member, encoding="utf-8-sig"))
            header = "open_time" if kind == "klines" else "calc_time"
            first = next(rows, None)
            if first and first[0] != header:
                rows = chain((first,), rows)
            if kind == "klines":
                items = [Bar(symbol, int(row[0]), float(row[1]), float(row[2]), float(row[3]),
                             float(row[4]), float(row[5]), float(row[7]), int(row[8]), float(row[10]))
                         for row in rows]
                times = sorted(bar.open_time for bar in items)
                if times != list(range(start, end, HOUR_MS)):
                    raise MarketDataError(f"Incomplete or duplicated hourly candles: {url}")
            else:
                items = [FundingRate(symbol, int(row[0]), float(row[2])) for row in rows]
                if not items or any(not start <= item.funding_time < end for item in items):
                    raise MarketDataError(f"Missing or out-of-month funding data: {url}")
    except (BadZipFile, KeyError, ValueError, IndexError, UnicodeError, csv.Error) as exc:
        raise MarketDataError(f"Invalid archive data: {url}: {exc}") from exc
    return items, {"url": url, "sha256": hashlib.sha256(data).hexdigest()}


def latest_archive_month(symbol: str, today: date) -> date:
    month = shift_month(today, -1)
    for _ in range(3):
        try:
            _read_archive("klines", symbol, month)
            _read_archive("funding", symbol, month)
            return month
        except ArchiveUnavailable:
            month = shift_month(month, -1)
    raise ArchiveUnavailable(f"No complete candle and funding archives for {symbol} in the last three months.")


def archive_panel(symbols, start, end):
    """Build a panel for [start, end), with a fixed, explicit universe."""
    first = datetime.fromtimestamp(start / 1000, timezone.utc).date().replace(day=1)
    month = first
    requests = []
    while month_time(month) < end:
        requests.extend((kind, symbol, month) for symbol in symbols for kind in ("klines", "funding"))
        month = shift_month(month, 1)

    bars, funding, sources = [], [], []
    with ThreadPoolExecutor(max_workers=8) as pool:
        files = pool.map(lambda args: _read_archive(*args), requests)
        for (kind, _, _), (items, source) in zip(requests, files):
            sources.append(source)
            (bars if kind == "klines" else funding).extend(items)
    universe = [UniverseMember(start, symbol, i, 0.0) for i, symbol in enumerate(symbols, 1)]
    return build_panel(start, end - HOUR_MS, symbols, bars, funding, universe), sources
