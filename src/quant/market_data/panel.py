"""
Panel T x N (czas x kontrakty) - read model dla wzorów (faza F1+). Czyste funkcje na numpy.

- siatka 1h: times[t] = open_time świecy; wiersz t opisuje świecę zamkniętą o times[t] + 1h;
- brak świecy = NaN (bez interpolacji);
- funding w wierszu t = ostatnia stawka rozliczona najpóźniej przy zamknięciu świecy t
  (funding_time <= times[t] + 1h) - wartość znana w chwili liczenia sygnału, nigdy późniejsza (DSL);
- funding_settled w wierszu t = stawka rozliczenia, które nastąpiło w czasie świecy t
  (times[t] < funding_time <= times[t] + 1h), NaN bez rozliczenia - prawdziwe zdarzenia (interwał 8 h, 4 h
  albo 1 h zależnie od kontraktu) do naliczania fundingu w backteście, niewidoczne dla DSL;
- universe[t, i] = kontrakt i należy do uniwersum obowiązującego w chwili times[t].
"""

from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

import numpy as np

from .domain import HOUR_MS, Bar, FundingRate, UniverseMember

BAR_FIELDS = ("open", "high", "low", "close", "volume", "quote_volume", "trades", "taker_buy_quote_volume")


@dataclass(frozen=True)
class Panel:
    times: np.ndarray                  # int64 [T]
    symbols: Tuple[str, ...]           # [N]
    fields: Dict[str, np.ndarray]      # nazwa -> float64 [T, N]; BAR_FIELDS + "funding"
    universe: np.ndarray               # bool [T, N]

    @property
    def shape(self) -> Tuple[int, int]:
        return len(self.times), len(self.symbols)


def build_panel(start: int, end: int, symbols: Sequence[str], bars: Sequence[Bar],
                funding: Sequence[FundingRate], snapshots: Sequence[UniverseMember]) -> Panel:
    start, end = (start // HOUR_MS) * HOUR_MS, (end // HOUR_MS) * HOUR_MS
    times = np.arange(start, end + HOUR_MS, HOUR_MS, dtype=np.int64)
    symbols = tuple(symbols)
    col = {s: i for i, s in enumerate(symbols)}
    T, N = len(times), len(symbols)

    fields = {name: np.full((T, N), np.nan) for name in BAR_FIELDS}
    for b in bars:
        i = col.get(b.symbol)
        if i is None or b.open_time < start or b.open_time > end or b.open_time % HOUR_MS:
            continue
        t = (b.open_time - start) // HOUR_MS
        for name in BAR_FIELDS:
            fields[name][t, i] = getattr(b, name)

    fields["funding"] = _funding_matrix(times, symbols, funding)
    fields["funding_settled"] = funding_events(times, symbols, funding)
    return Panel(times=times, symbols=symbols, fields=fields, universe=_universe_mask(times, col, snapshots))


FALLBACK_FUNDING_PERIOD_MS = 8 * HOUR_MS


def settlement_rates(panel) -> np.ndarray:
    """[T, N] stawka rozliczona przy zamknięciu świecy t, 0 bez rozliczenia - podstawa naliczania fundingu
    (backtest, paper, śledzenie modelu). Z prawdziwych zdarzeń (funding_settled); panel bez nich (syntetyczny)
    - ostatnia znana stawka co 8 h."""
    if "funding_settled" in panel.fields:
        return np.nan_to_num(panel.fields["funding_settled"])
    times = np.asarray(panel.times)
    grid = (times + HOUR_MS) % FALLBACK_FUNDING_PERIOD_MS == 0
    return np.nan_to_num(panel.fields["funding"]) * grid[:, None]


def funding_events(times: np.ndarray, symbols: Tuple[str, ...], funding: Sequence[FundingRate]) -> np.ndarray:
    """[T, N]: stawka rozliczona w czasie świecy t (times[t] < funding_time <= times[t] + 1h), inaczej NaN."""
    out = np.full((len(times), len(symbols)), np.nan)
    if len(times) == 0:
        return out
    col = {s: i for i, s in enumerate(symbols)}
    closes = times + HOUR_MS
    for f in funding:
        i = col.get(f.symbol)
        if i is None:
            continue
        t = int(np.searchsorted(closes, f.funding_time, side="left"))   # pierwsza świeca zamknięta >= funding_time
        if t < len(times) and times[t] < f.funding_time:
            out[t, i] = f.rate if np.isnan(out[t, i]) else out[t, i] + f.rate
    return out


def _funding_matrix(times: np.ndarray, symbols: Tuple[str, ...], funding: Sequence[FundingRate]) -> np.ndarray:
    out = np.full((len(times), len(symbols)), np.nan)
    by_symbol: Dict[str, List[FundingRate]] = {}
    for f in funding:
        by_symbol.setdefault(f.symbol, []).append(f)
    closes = times + HOUR_MS
    for i, sym in enumerate(symbols):
        rates = sorted(by_symbol.get(sym, []), key=lambda f: f.funding_time)
        if not rates:
            continue
        ft = np.array([f.funding_time for f in rates], dtype=np.int64)
        values = np.array([f.rate for f in rates])
        idx = np.searchsorted(ft, closes, side="right") - 1   # ostatnia stawka z funding_time <= zamknięcie
        known = idx >= 0
        out[known, i] = values[idx[known]]
    return out


def _universe_mask(times: np.ndarray, col: Dict[str, int], snapshots: Sequence[UniverseMember]) -> np.ndarray:
    mask = np.zeros((len(times), len(col)), dtype=bool)
    by_time: Dict[int, List[str]] = {}
    for m in snapshots:
        by_time.setdefault(m.snapshot_time, []).append(m.symbol)
    snap_times = sorted(by_time)
    if not snap_times:
        return mask
    st = np.array(snap_times, dtype=np.int64)
    idx = np.searchsorted(st, times, side="right") - 1        # snapshot obowiązujący w chwili times[t]
    for k, t0 in enumerate(snap_times):
        rows = idx == k
        for sym in by_time[t0]:
            i = col.get(sym)
            if i is not None:
                mask[rows, i] = True
    return mask
