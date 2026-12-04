"""
Faktory ryzyka i ich ekspozycje (model ryzyka w stylu Barra, uproszczony do krypto perpów). Czyste funkcje.

Faktor (Strategy) liczy surową ekspozycję każdego kontraktu w chwili wiersza t panelu, wyłącznie z danych
do t włącznie. Rejestr FACTORS (Registry, jak OPERATORS w module formula) to jedyna lista dostępnych
faktorów: ustawienia kont i research odwołują się do nich po nazwie.

Ekspozycje są standaryzowane przekrojowo (z-score, winsoryzacja +-3) i brak danych dostaje 0, czyli
średnią ekspozycję - kontrakt bez historii nie wypada z portfela, tylko nie jest neutralizowany.
Standaryzacja nie zmienia wyniku neutralizacji (regresja z wyrazem wolnym jest niezmiennicza względem
przekształceń afinicznych regresorów), zabezpiecza tylko przed wartościami skrajnymi.

Moduł nie importuje niczego z projektu: wejście to obiekt z atrybutami times, symbols, fields
(close, quote_volume: [T, N]) - np. market_data.Panel.
"""

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

import numpy as np

HOURS_PER_DAY = 24
WINSOR_K = 3.0
BLUME_PRIOR = 1.0          # beta ściągana do 1 (Blume 1975): beta_adj = (1 - shrink) * beta + shrink * 1


@dataclass(frozen=True)
class RiskSettings:
    factors: Tuple[str, ...] = ("market",)   # puste = tylko neutralność dolarowa (demean)
    lookback_days: int = 30
    min_days: int = 20                        # mniej dziennych obserwacji = brak ekspozycji (0)
    beta_shrink: float = 1 / 3
    market_symbol: str = "BTCUSDT"

    def __post_init__(self):
        unknown = [f for f in self.factors if f not in FACTORS]
        if unknown:
            raise ValueError(f"unknown risk factors: {unknown}; available: {sorted(FACTORS)}")


def parse_factors(value: Any) -> Tuple[str, ...]:
    """'market,size' | ['market'] | 'none' | '' -> krotka nazw (bez duplikatów, w kolejności)."""
    if value is None:
        return RiskSettings.factors
    items: Iterable[str] = value.split(",") if isinstance(value, str) else value
    names = [str(v).strip() for v in items if str(v).strip() and str(v).strip().lower() != "none"]
    return tuple(dict.fromkeys(names))


def daily_returns(close: np.ndarray, end_row: int, days: int) -> np.ndarray:
    """Dzienne stopy zwrotu [<=days, N] z close świec 1h co 24 wiersze, kończąc na end_row (włącznie)."""
    rows = [end_row - HOURS_PER_DAY * k for k in range(days, -1, -1) if end_row - HOURS_PER_DAY * k >= 0]
    if len(rows) < 2:
        return np.zeros((0, close.shape[1]))
    px = close[rows]
    with np.errstate(divide="ignore", invalid="ignore"):
        return px[1:] / px[:-1] - 1.0


# ─────────── faktory (Strategy) ───────────

@dataclass(frozen=True)
class Factor:
    name: str
    doc: str
    raw: Callable[[Any, int, RiskSettings], np.ndarray]     # (inputs, t, settings) -> [N], NaN = brak danych


def _market_beta(inputs: Any, t: int, s: RiskSettings) -> np.ndarray:
    symbols = list(inputs.symbols)
    n = len(symbols)
    if s.market_symbol not in symbols:
        return np.full(n, np.nan)
    r = daily_returns(inputs.fields["close"], t, s.lookback_days)
    m = r[:, symbols.index(s.market_symbol)]
    out = np.full(n, np.nan)
    for j in range(n):
        ok = ~np.isnan(r[:, j]) & ~np.isnan(m)
        if ok.sum() < s.min_days:
            continue
        x, y = m[ok] - m[ok].mean(), r[ok, j] - r[ok, j].mean()
        var = (x * x).sum()
        if var > 0:
            out[j] = (1 - s.beta_shrink) * (x * y).sum() / var + s.beta_shrink * BLUME_PRIOR
    return out


def _size(inputs: Any, t: int, s: RiskSettings) -> np.ndarray:
    """Płynność jako proxy rozmiaru (kapitalizacji nie mamy): log średniego obrotu USDT z okna."""
    qv = inputs.fields["quote_volume"][max(0, t + 1 - s.lookback_days * HOURS_PER_DAY):t + 1]
    enough = (~np.isnan(qv)).sum(axis=0) >= s.min_days * HOURS_PER_DAY
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.nanmean(np.where(qv > 0, qv, np.nan), axis=0) if len(qv) else np.full(qv.shape[1], np.nan)
        return np.where(enough & (mean > 0), np.log(np.where(mean > 0, mean, 1.0)), np.nan)


def _momentum(inputs: Any, t: int, s: RiskSettings) -> np.ndarray:
    """Stopa zwrotu z okna bez ostatniej doby (klasyczne pominięcie krótkiego reversalu)."""
    r = daily_returns(inputs.fields["close"], t, s.lookback_days)[:-1]
    enough = (~np.isnan(r)).sum(axis=0) >= s.min_days - 1
    return np.where(enough, np.nansum(np.log1p(r), axis=0), np.nan) if len(r) else np.full(r.shape[1], np.nan)


def _volatility(inputs: Any, t: int, s: RiskSettings) -> np.ndarray:
    r = daily_returns(inputs.fields["close"], t, s.lookback_days)
    enough = (~np.isnan(r)).sum(axis=0) >= s.min_days
    with np.errstate(invalid="ignore"):
        return np.where(enough, np.nanstd(r, axis=0), np.nan) if len(r) else np.full(r.shape[1], np.nan)


FACTORS: Dict[str, Factor] = {f.name: f for f in [
    Factor("market", "beta to BTC from daily returns (Blume-adjusted toward 1)", _market_beta),
    Factor("size", "log of average USDT volume (liquidity as a size proxy)", _size),
    Factor("momentum", "return over the lookback window, skipping the last day", _momentum),
    Factor("volatility", "standard deviation of daily returns", _volatility),
]}


# ─────────── ekspozycje ───────────

def standardize(x: np.ndarray, mask: Optional[np.ndarray] = None) -> np.ndarray:
    """Z-score przekrojowy z winsoryzacją; NaN i kontrakty spoza maski -> 0 (średnia ekspozycja)."""
    x = np.asarray(x, dtype=float)
    ok = ~np.isnan(x) & (True if mask is None else mask)
    out = np.zeros(x.shape)
    if ok.sum() < 2:
        return out
    std = x[ok].std()
    if std > 0:
        out[ok] = np.clip((x[ok] - x[ok].mean()) / std, -WINSOR_K, WINSOR_K)
    return out


def factor_exposures(inputs: Any, t: int, settings: RiskSettings) -> np.ndarray:
    """Macierz ekspozycji [N, K] w wierszu t (kolejność jak settings.factors); K = 0, gdy brak faktorów.
    Standaryzacja po kontraktach z uniwersum w chwili t - niezależna od wzoru, więc da się ją cache'ować."""
    n = len(inputs.symbols)
    if not settings.factors:
        return np.zeros((n, 0))
    universe = getattr(inputs, "universe", None)
    mask = np.asarray(universe[t], dtype=bool) if universe is not None else None
    return np.column_stack([standardize(FACTORS[name].raw(inputs, t, settings), mask) for name in settings.factors])


class ExposureCache:
    """Memoizacja ekspozycji per wiersz panelu. Ekspozycje nie zależą od wzoru, a sito i monitor liczą
    setki wzorów na tym samym panelu - liczymy je raz (jak cache poddrzew w ewaluatorze wzorów)."""

    def __init__(self, inputs: Any, settings: RiskSettings):
        self.inputs, self.settings = inputs, settings
        self._rows: Dict[int, np.ndarray] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.settings.factors)

    def at(self, t: int) -> np.ndarray:
        t = int(t)
        if t not in self._rows:
            self._rows[t] = factor_exposures(self.inputs, t, self.settings)
        return self._rows[t]
