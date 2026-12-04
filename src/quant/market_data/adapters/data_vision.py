"""
Historia z archiwów Binance Data Vision -> Panel (raport nocny bez bazy, sekcja 17 projektu).

Uniwersum liczone tak samo jak w produkcji (universe.select_members): snapshot na początek każdego
miesiąca, top `universe_size` kandydatów wg wolumenu USDT z `universe_lookback_days` przed snapshotem, z
wymaganym pokryciem świec. Kandydaci to stała lista (nie dzisiejszy ranking z /fapi), więc kontrakty,
które spadły z rankingu albo zostały zdjęte, nadal mogą trafić do historycznego uniwersum, dopóki mają
archiwa - survivorship bias zostaje tylko w wyborze listy.

Klient archiwów (src/api/exchanges/binance_data_vision.py) jest jedynym miejscem z HTTP.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np

from ..domain import HOUR_MS, STABLE_BASES, Bar, FundingRate, MarketDataError, UniverseMember
from ..panel import Panel, build_panel
from ..settings import MarketDataSettings
from ..universe import month_start, next_month_start, select_members, snapshot_times, window_bounds

DAY_MS = 24 * HOUR_MS


def month_label(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def months(start: int, end: int) -> List[int]:
    """Początki miesięcy pokrywających [start, end]."""
    out, t = [], month_start(start)
    while t <= end:
        out.append(t)
        t = next_month_start(t)
    return out


def parse_bars(symbol: str, rows: Sequence[Sequence[str]]) -> List[Bar]:
    # open_time, open, high, low, close, volume, close_time, quote_volume, count, taker_buy_volume,
    # taker_buy_quote_volume, ignore
    try:
        return [Bar(symbol, int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]),
                    float(r[7]), int(r[8]), float(r[10])) for r in rows]
    except (ValueError, IndexError) as e:
        raise MarketDataError(f"{symbol}: invalid kline row ({e})") from e


def parse_funding(symbol: str, rows: Sequence[Sequence[str]]) -> List[FundingRate]:
    # calc_time, funding_interval_hours, last_funding_rate
    try:
        return [FundingRate(symbol, int(r[0]), float(r[2])) for r in rows]
    except (ValueError, IndexError) as e:
        raise MarketDataError(f"{symbol}: invalid funding row ({e})") from e


class DataVisionHistory:
    def __init__(self, client: Any, workers: int = 8):
        self.client = client              # BinanceDataVisionClient (ApiFabric.get_binance_data_vision_api)
        self.workers = workers

    def latest_month(self, now_ms: int, probe: str = "BTCUSDT") -> int:
        """Początek ostatniego opublikowanego miesiąca (archiwum miesiąca M pojawia się w pierwszych dniach M+1)."""
        t = month_start(now_ms)
        for _ in range(3):
            t = month_start(t - 1)
            if self.client.monthly("klines", probe, month_label(t)) is not None:
                return t
        raise MarketDataError(f"no monthly archive for {probe} in the last 3 months")

    def load(self, symbols: Sequence[str], start: int, end: int) -> Tuple[List[Bar], List[FundingRate], List[Dict]]:
        """Świece i funding kandydatów z miesięcy pokrywających [start, end]; brak archiwum = brak danych."""
        jobs = [(kind, s, month_label(m)) for m in months(start, end) for s in symbols
                for kind in ("klines", "funding")]
        bars: List[Bar] = []
        funding: List[FundingRate] = []
        sources: List[Dict] = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for (kind, symbol, month), archive in zip(jobs, pool.map(lambda j: self.client.monthly(*j), jobs)):
                if archive is None:
                    continue
                sources.append({"url": archive.url, "sha256": archive.sha256})
                if kind == "klines":
                    bars.extend(b for b in parse_bars(symbol, archive.rows) if start <= b.open_time <= end)
                else:
                    funding.extend(parse_funding(symbol, archive.rows))
        return bars, funding, sources


def universe_members(bars: Sequence[Bar], start: int, end: int, settings: MarketDataSettings) -> List[UniverseMember]:
    """Snapshoty uniwersum na początki miesięcy w (start, end] z barów w pamięci (jak rebuild_universe)."""
    excluded = {b.symbol for b in bars if b.symbol.removesuffix(settings.quote) in STABLE_BASES}
    window_hours = settings.universe_lookback_days * 24
    grouped: Dict[str, List[Tuple[int, float]]] = {}
    for b in bars:
        grouped.setdefault(b.symbol, []).append((b.open_time, b.quote_volume))
    by_symbol: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
    for symbol, rows in grouped.items():
        rows.sort()
        by_symbol[symbol] = (np.array([t for t, _ in rows], dtype=np.int64), np.array([v for _, v in rows]))
    members: List[UniverseMember] = []
    for t in snapshot_times(start, end):
        lo, hi = window_bounds(t, settings.universe_lookback_days)
        stats: Dict[str, Tuple[float, int]] = {}
        for symbol, (times, volume) in by_symbol.items():
            i, j = np.searchsorted(times, lo), np.searchsorted(times, hi)
            if j > i:
                stats[symbol] = (float(volume[i:j].sum()), int(j - i))
        members.extend(select_members(t, stats, settings.universe_size, window_hours,
                                      settings.universe_min_coverage, excluded=excluded))
    return members


def archive_panel(history: DataVisionHistory, symbols: Sequence[str], start: int, end: int,
                  settings: MarketDataSettings = MarketDataSettings()) -> Tuple[Panel, List[UniverseMember], List[Dict]]:
    """Panel [start, end] z uniwersum w czasie. Pierwszy snapshot to początek miesiąca po `start`, więc
    pierwszy miesiąc służy tylko za okno rankingu (sito i tak zaczyna od pierwszego uniwersum)."""
    bars, funding, sources = history.load(symbols, start, end)
    if not bars:
        raise MarketDataError("no kline archives for the requested symbols and months")
    members = universe_members(bars, start, end, settings)
    symbols = sorted({m.symbol for m in members})
    return build_panel(start, end, symbols, bars, funding, members), members, sources
