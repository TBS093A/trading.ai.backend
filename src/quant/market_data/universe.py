"""
Uniwersum w czasie (bez survivorship bias) - czyste funkcje.

Snapshot na początek każdego miesiąca UTC: top N kontraktów wg sumy wolumenu USDT z okna PRZED
snapshotem (tylko świece z open_time < snapshot), z wymaganym pokryciem świec w oknie (świeże listingi
odpadają). Członkostwo obowiązuje do następnego snapshotu. Ranking nie używa dzisiejszego wolumenu
dla przeszłości - "dzisiejszy top 30" to z definicji monety, które przetrwały.

Znane ograniczenie: kontrakty zdjęte z Binance przed startem pobierania nie mają świec, więc nie mogą
trafić do historycznego uniwersum (część survivorship bias zostaje dla najstarszych lat).
"""

from datetime import datetime, timezone
from typing import Dict, Iterable, List, Tuple

from .domain import HOUR_MS, UniverseMember


def month_start(ms: int) -> int:
    d = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return int(datetime(d.year, d.month, 1, tzinfo=timezone.utc).timestamp() * 1000)


def next_month_start(ms: int) -> int:
    d = datetime.fromtimestamp(month_start(ms) / 1000, tz=timezone.utc)
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp() * 1000)


def snapshot_times(first_bar_ms: int, now_ms: int) -> List[int]:
    """Początki miesięcy po pierwszej świecy, do now włącznie."""
    out, t = [], next_month_start(first_bar_ms)
    while t <= now_ms:
        out.append(t)
        t = next_month_start(t)
    return out


def select_members(snapshot_time: int, stats: Dict[str, Tuple[float, int]], size: int, window_hours: int,
                   min_coverage: float, excluded: Iterable[str] = ()) -> List[UniverseMember]:
    """stats: symbol -> (suma quote_volume, liczba świec) z okna przed snapshotem."""
    excluded = set(excluded)
    min_bars = int(window_hours * min_coverage)
    eligible = [(vol, sym) for sym, (vol, n) in stats.items()
                if sym not in excluded and n >= min_bars and vol > 0]
    eligible.sort(key=lambda x: (-x[0], x[1]))      # remis: alfabetycznie (deterministycznie)
    return [UniverseMember(snapshot_time=snapshot_time, symbol=sym, rank=i + 1, quote_volume=vol)
            for i, (vol, sym) in enumerate(eligible[:size])]


def window_bounds(snapshot_time: int, lookback_days: int) -> Tuple[int, int]:
    """Okno rankingu [start, end): wyłącznie świece zamknięte przed snapshotem."""
    return snapshot_time - lookback_days * 24 * HOUR_MS, snapshot_time
