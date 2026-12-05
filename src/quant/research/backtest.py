"""
Backtest przekrojowy (sekcja 6 projektu) - czyste funkcje na numpy.

Dla każdej chwili rebalansu (świeca t zamyka się o rebalance_hour UTC, co rebalance_hours godzin):
1. score[t] -> neutralizacja względem faktorów ryzyka (portfolio.neutralize, ekspozycje z risk; domyślnie
   beta do BTC) -> wagi docelowe (portfolio.target_weights), tylko z danych do świecy t;
   IC i spread liczone są ze score'u po neutralizacji - sito ocenia alfę, a nie ukryty zakład na rynek;
2. wejście po open[t+1] (nigdy na świecy sygnału), wyjście po open[t+1+H] = wejście następnego rebalansu;
3. wykonanie od rzeczywistych pozycji: pozycje z poprzedniego okresu dryfują z cenami (waga_i * (1 + r_i) /
   (1 + wynik portfela)), obrót = sum |w_wykonane - w_po_dryfie|, koszt = (fee + slippage) * obrót - jak
   na koncie, które liczy zlecenia od pozycji, a nie od poprzednich wag docelowych;
4. kontrakt bez ceny wejścia (luka, delisting): zlecenie niewykonane - nowa pozycja się nie otwiera (zero
   wyniku, fundingu i kosztu), a dotychczasowa zostaje z ekspozycją po dryfie i wyceną od ostatniej ceny;
5. funding z prawdziwych rozliczeń w czasie trzymania (market_data.settlement_rates: zdarzenia 8 h / 4 h /
   1 h z danych), od ekspozycji w chwili rozliczenia: waga wykonana x close świecy rozliczenia / cena
   wejścia (stała ilość kontraktu, jak paper; close świecy przybliża cenę rozliczeniową); long płaci dodatni
   funding, short go dostaje.

Kontrakt bez ceny wyjścia (delisting w trakcie) zamyka się po ostatnim dostępnym close. Okno metryk
[start, end): rebalans należy do okna, gdy start <= chwila rebalansu i wyjście < end. result.weights = wagi docelowe
z chwili rebalansu (tylko dane do świecy sygnału), result.held = wagi wykonane.
"""

from dataclasses import dataclass, field
from typing import Dict, Optional, Sequence

import numpy as np

from ..market_data import settlement_rates
from ..portfolio import WeightSettings, portfolio_signal, target_weights
from ..risk import ExposureCache, RiskSettings

# Zmiana mechaniki backtestu = nowa wersja; wyniki różnych wersji nie są porównywane.
# Pilnuje tego tests/unit/test_quant_golden.py (wynik baseline'ów vs zapisany snapshot).
# 2: neutralizacja faktorów ryzyka przed wagami (domyślnie beta do BTC).
# 3: sygnał przez portfolio_signal (z-score z winsoryzacją, potem neutralizacja) - jak na koncie;
#    wcześniej backtest neutralizował surowy score i przy wartościach odstających wagi różniły się od konta.
# 4: wybór kontraktów bez open[t+1] (świeca po sygnale); brak świecy wejścia = zlecenie niewykonane.
# 5: okna metryk po chwili wyjścia (rebalans przecinający granicę nie należy do żadnego okna); obrót i koszt
#    od pozycji po dryfie cen; brak ceny wejścia nie otwiera pozycji (zero fundingu), zostawia dotychczasową;
#    funding z prawdziwych rozliczeń (interwał z danych) od wykonanej ekspozycji.
# 6: koniec okna wyłączny także dla wyjścia (wyjście w chwili end = pierwsza cena następnego okna); funding
#    od ekspozycji w chwili rozliczenia (waga x cena rozliczenia / cena wejścia) - jak paper (ilość x cena).
ENGINE_VERSION = 6
HOUR_MS = 3_600_000
DECAY_HORIZONS = (4, 24, 72, 168)


@dataclass(frozen=True)
class CostModel:
    fee: float = 0.0005          # taker 0.05% od wartości obrotu
    slippage: float = 0.0002     # 0.02%

    @property
    def per_turnover(self) -> float:
        return self.fee + self.slippage


@dataclass(frozen=True)
class BacktestSettings:
    rebalance_hours: int = 24
    rebalance_hour_utc: int = 0
    costs: CostModel = CostModel()
    weights: WeightSettings = WeightSettings()
    risk: RiskSettings = RiskSettings()


@dataclass
class BacktestResult:
    """Szeregi per rebalans (długość R)."""
    times: np.ndarray            # chwila rebalansu (ms) = zamknięcie świecy sygnału
    gross: np.ndarray
    funding: np.ndarray          # wkład fundingu (ujemny = koszt)
    cost: np.ndarray
    net: np.ndarray
    turnover: np.ndarray
    ic: np.ndarray               # Pearson score vs stopa zwrotu z okresu trzymania
    rank_ic: np.ndarray          # Spearman
    spread: np.ndarray           # górny minus dolny kwintyl stóp zwrotu
    coverage: np.ndarray         # kontrakty z sygnałem / kontrakty w uniwersum
    decay: Dict[int, np.ndarray] = field(default_factory=dict)   # horyzont (h) -> rank IC per rebalans
    regime: Optional[np.ndarray] = None                            # up | down | side (trend BTC) per rebalans
    weights: Optional[np.ndarray] = None                           # [R, N] wagi docelowe ustalone w chwili rebalansu
    held: Optional[np.ndarray] = None                              # [R, N] wagi wykonane (po niewykonanych zleceniach)

    def select(self, mask: np.ndarray) -> "BacktestResult":
        return BacktestResult(
            times=self.times[mask], gross=self.gross[mask], funding=self.funding[mask], cost=self.cost[mask],
            net=self.net[mask], turnover=self.turnover[mask], ic=self.ic[mask], rank_ic=self.rank_ic[mask],
            spread=self.spread[mask], coverage=self.coverage[mask],
            decay={h: v[mask] for h, v in self.decay.items()},
            regime=None if self.regime is None else self.regime[mask],
            weights=None if self.weights is None else self.weights[mask],
            held=None if self.held is None else self.held[mask],
        )

    def between(self, start: int, end: int, hold_hours: int) -> "BacktestResult":
        """Rebalanse, których cały wynik leży w oknie [start, end): start <= chwila rebalansu i wyjście
        (chwila + hold_hours) < end. Cena wyjścia to open świecy o chwili wyjścia, więc wyjście równe end
        byłoby wycenione pierwszą ceną następnego okna. Rebalans otwarty przed granicą i zamknięty na niej lub
        za nią nie należy do żadnego z sąsiednich okien. IC dla dłuższych horyzontów (decay): obserwacja
        w chwili end lub później -> NaN."""
        sub = self.select((self.times >= start) & (self.times + hold_hours * HOUR_MS < end))
        sub.decay = {h: np.where(sub.times + h * HOUR_MS < end, v, np.nan) for h, v in sub.decay.items()}
        return sub

    def __len__(self) -> int:
        return len(self.times)


def rankdata(x: np.ndarray) -> np.ndarray:
    """Rangi 1..n, remisy = średnia pozycja (jak scipy.stats.rankdata)."""
    order = np.argsort(x, kind="mergesort")
    ranks = np.empty(len(x))
    ranks[order] = np.arange(1, len(x) + 1)
    sorted_x = x[order]
    start = 0
    for i in range(1, len(x) + 1):
        if i == len(x) or sorted_x[i] != sorted_x[start]:
            if i - start > 1:
                ranks[order[start:i]] = (start + 1 + i) / 2.0
            start = i
    return ranks


def correlation(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 3:
        return np.nan
    a, b = a - a.mean(), b - b.mean()
    denom = np.sqrt((a * a).sum() * (b * b).sum())
    return float((a * b).sum() / denom) if denom > 0 else np.nan


def rebalance_rows(times: np.ndarray, settings: BacktestSettings) -> np.ndarray:
    """Wiersze świec, których zamknięcie to chwila rebalansu."""
    period = settings.rebalance_hours * HOUR_MS
    offset = settings.rebalance_hour_utc * HOUR_MS
    return np.flatnonzero((times + HOUR_MS - offset) % period == 0)


def _exit_prices(open_: np.ndarray, close: np.ndarray, entry_row: int, exit_row: int) -> np.ndarray:
    exit_price = open_[exit_row].copy()
    missing = np.isnan(exit_price)
    if missing.any():
        # ostatnie dostępne close w czasie trzymania (delisting / luka w danych)
        window = close[entry_row:exit_row][:, missing]
        last = np.full(window.shape[1], np.nan)
        for j in range(window.shape[1]):
            valid = np.flatnonzero(~np.isnan(window[:, j]))
            if len(valid):
                last[j] = window[valid[-1], j]
        exit_price[missing] = last
    return exit_price


def _relative_prices(close: np.ndarray, mark: np.ndarray, start: int, stop: int) -> np.ndarray:
    """[stop - start, N]: close świecy (= cena przy rozliczeniu na jej zamknięciu) / cena wejścia. Brak świecy
    = ostatnia znana cena w okresie (na starcie cena wejścia); bez ceny wejścia 0 (brak pozycji)."""
    prices = close[start:stop].copy()
    last = mark.copy()
    for k in range(prices.shape[0]):
        row = prices[k]
        missing = np.isnan(row)
        row[missing] = last[missing]
        last = row
    with np.errstate(invalid="ignore", divide="ignore"):
        rel = prices / mark
    return np.nan_to_num(rel)


def _last_price(close: np.ndarray, t: int) -> np.ndarray:
    """Ostatnie dostępne close do świecy t włącznie (wycena pozycji, której nie da się dziś handlować)."""
    window = close[:t + 1]
    valid = ~np.isnan(window)
    has = valid.any(axis=0)
    last_row = window.shape[0] - 1 - np.argmax(valid[::-1], axis=0)
    out = np.full(close.shape[1], np.nan)
    out[has] = window[last_row[has], np.flatnonzero(has)]
    return out


def _rank_ic(score: np.ndarray, ret: np.ndarray) -> float:
    ok = ~np.isnan(score) & ~np.isnan(ret)
    return correlation(rankdata(score[ok]), rankdata(ret[ok])) if ok.sum() >= 3 else np.nan


def run_backtest(score: np.ndarray, inputs, settings: BacktestSettings = BacktestSettings(),
                 market_column: Optional[int] = None, exposures: Optional[ExposureCache] = None) -> BacktestResult:
    """score [T, N] (NaN poza uniwersum) na panelu inputs (times, fields open/close/funding, universe).
    exposures - cache ekspozycji współdzielony przez wzory liczone na tym samym panelu (sito, monitor);
    None = lokalny cache dla tego wywołania."""
    if exposures is None:
        exposures = ExposureCache(inputs, settings.risk)
    times = np.asarray(inputs.times)
    open_, close = inputs.fields["open"], inputs.fields["close"]
    rates = settlement_rates(inputs)                 # stawka przy zamknięciu świecy t, 0 bez rozliczenia
    universe = np.asarray(inputs.universe, dtype=bool)
    H = settings.rebalance_hours
    rows = [t for t in rebalance_rows(times, settings) if t + 1 + H < len(times)]

    out = {k: [] for k in ("times", "gross", "funding", "cost", "net", "turnover", "ic", "rank_ic", "spread",
                           "coverage")}
    decay = {h: [] for h in DECAY_HORIZONS}
    btc, target_rows, held_rows = [], [], []
    N = score.shape[1]
    drifted = np.zeros(N)                            # pozycje z poprzedniego okresu po dryfie cen

    for t in rows:
        entry_row, exit_row = t + 1, t + 1 + H
        # Wagi docelowe tylko z danych do świecy t włącznie - jak na koncie.
        s = portfolio_signal([score[t]], [1.0], exposures.at(t) if exposures.enabled else None)
        weights = target_weights(s, settings.weights)
        entry = open_[entry_row]
        entry = np.where(entry > 0, entry, np.nan)
        exit_price = _exit_prices(open_, close, entry_row, exit_row)
        ret = exit_price / entry - 1.0                                     # surowa (NaN) - do IC

        # Wykonanie: bez ceny wejścia zlecenie nie przechodzi - zostaje dotychczasowa pozycja (po dryfie),
        # wyceniana od ostatniej znanej ceny; nowa pozycja się nie otwiera.
        tradable = ~np.isnan(entry)
        held = np.where(tradable, weights, drifted)
        mark = np.where(tradable, entry, _last_price(close, t))
        held_ret = np.nan_to_num(exit_price / mark - 1.0)
        held = np.where(np.isnan(mark) & ~tradable, 0.0, held)          # nigdy nie wycenione - brak pozycji
        # rozliczenia w czasie trzymania od ekspozycji w chwili rozliczenia: stała ilość kontraktu, więc
        # ekspozycja = waga x cena rozliczenia / cena wejścia (jak paper: ilość x cena przy rozliczeniu)
        fund = (rates[entry_row:exit_row] * _relative_prices(close, mark, entry_row, exit_row)).sum(axis=0)

        gross = float(np.sum(held * held_ret))
        fund_pnl = float(-np.sum(held * fund))
        turnover = float(np.abs(held - drifted).sum())
        cost = turnover * settings.costs.per_turnover
        growth = 1.0 + gross + fund_pnl - cost
        drifted = held * (1.0 + held_ret) / growth if growth > 0 else np.zeros(N)
        # Brak jakiejkolwiek ceny przez cały okres = kontrakt zniknął (delisting): giełda rozlicza go po
        # ostatniej cenie, więc nie przechodzi dalej jako wieczna pozycja i nie generuje obrotu.
        drifted[np.isnan(exit_price) & ~tradable] = 0.0
        target_rows.append(weights)
        held_rows.append(held)

        out["times"].append(times[t] + HOUR_MS)
        out["gross"].append(gross)
        out["funding"].append(fund_pnl)
        out["cost"].append(cost)
        out["net"].append(gross + fund_pnl - cost)
        out["turnover"].append(turnover)

        ok = ~np.isnan(s) & ~np.isnan(ret)
        out["ic"].append(correlation(s[ok], ret[ok]) if ok.sum() >= 3 else np.nan)
        out["rank_ic"].append(_rank_ic(s, ret))
        out["spread"].append(_quintile_spread(s[ok], ret[ok]))
        members = universe[t].sum()
        out["coverage"].append(float((~np.isnan(score[t]) & universe[t]).sum() / members) if members else 0.0)
        for h in DECAY_HORIZONS:
            if entry_row + h < len(times):
                decay[h].append(_rank_ic(s, open_[entry_row + h] / entry - 1.0))
            else:
                decay[h].append(np.nan)
        btc.append(close[t, market_column] if market_column is not None else np.nan)

    arrays = {k: np.asarray(v, dtype=float) for k, v in out.items()}
    arrays["times"] = np.asarray(out["times"], dtype=np.int64)
    empty = np.zeros((0, score.shape[1]))
    return BacktestResult(**arrays, decay={h: np.asarray(v, dtype=float) for h, v in decay.items()},
                          regime=market_regimes(np.asarray(btc, dtype=float)),
                          weights=np.vstack(target_rows) if target_rows else empty,
                          held=np.vstack(held_rows) if held_rows else empty)


def market_regimes(btc_close: np.ndarray, window: int = 30, slope: int = 7) -> np.ndarray:
    """Reżim rynku per rebalans z cen BTC w chwilach rebalansu (przy rebalansie dziennym: średnia 30 dni,
    nachylenie 7 dni). up = cena nad średnią i średnia rośnie, down - odwrotnie, inaczej side.
    Tylko dane do chwili rebalansu włącznie."""
    n = len(btc_close)
    labels = np.full(n, "side", dtype=object)
    means = np.full(n, np.nan)
    for i in range(window - 1, n):
        w = btc_close[i - window + 1:i + 1]
        if not np.isnan(w).any():
            means[i] = w.mean()
    for i in range(n):
        if i - slope < 0 or np.isnan(means[i]) or np.isnan(means[i - slope]) or np.isnan(btc_close[i]):
            continue
        if btc_close[i] > means[i] and means[i] > means[i - slope]:
            labels[i] = "up"
        elif btc_close[i] < means[i] and means[i] < means[i - slope]:
            labels[i] = "down"
    return labels


def _quintile_spread(score: np.ndarray, ret: np.ndarray) -> float:
    n = len(score)
    if n < 5:
        return np.nan
    order = np.argsort(score, kind="mergesort")
    k = max(1, n // 5)
    return float(ret[order[-k:]].mean() - ret[order[:k]].mean())


def score_correlation(a: np.ndarray, b: np.ndarray, rows: Sequence[int]) -> float:
    """Średnia przekrojowa korelacja rangowa dwóch score'ów w wierszach rebalansu (min. MIN_ASSETS wspólnych
    kontraktów w wierszu). Miara, czy nowy wzór wnosi coś ponad aktywne."""
    values = []
    for t in rows:
        ok = ~np.isnan(a[t]) & ~np.isnan(b[t])
        if ok.sum() >= 5:
            c = correlation(rankdata(a[t][ok]), rankdata(b[t][ok]))
            if not np.isnan(c):
                values.append(c)
    return float(np.mean(values)) if values else float("nan")


def market_column(symbols: Sequence[str], market_symbol: str = "BTCUSDT") -> Optional[int]:
    symbols = list(symbols)
    return symbols.index(market_symbol) if market_symbol in symbols else None
