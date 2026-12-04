"""
Reguły emerytury aktywnych wzorów (sekcja 12 projektu) - czyste funkcje na dziennych wynikach z paper / live.

1. IC: średnie rank IC z ostatnich 30 dni < 0 i t-stat < -1 (min. 20 dni historii);
2. drawdown: obsunięcie z ostatnich 20 dni głębsze niż 3 sigma backtestu (sigma dzienna * sqrt(20));
3. korelacja: dwa aktywne wzory ze średnią korelacją rangową score'ów > 0.85 - zostaje lepszy (score).
"""

import math
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Sequence, Tuple

import numpy as np


@dataclass(frozen=True)
class MonitorSettings:
    lookback_days: int = 240           # panel: historia do sigmy backtestu + okres paper
    ic_window_days: int = 30
    min_days: int = 20
    ic_t_threshold: float = -1.0
    dd_window_days: int = 20
    dd_sigma: float = 3.0
    sigma_min_days: int = 30           # mniej dni backtestu przed paper -> reguła drawdown nieaktywna
    max_corr: float = 0.85
    corr_window_days: int = 30
    icir_min_days: int = 10            # ICIR dla wag portfela (execution) od tylu dni paper
    suggest_repeat_days: int = 7       # formula.retire_suggested dla tego samego wzoru najwyżej raz na tydzień


def _clean(values: Sequence[Optional[float]]) -> np.ndarray:
    arr = np.array([v for v in values if v is not None], dtype=float)
    return arr[~np.isnan(arr)]


def t_stat(values: Sequence[Optional[float]]) -> Optional[float]:
    x = _clean(values)
    if len(x) < 2 or not x.std(ddof=1) > 0:
        return None
    return float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x))))


def realized_icir(rank_ics: Sequence[Optional[float]], min_days: int) -> Optional[float]:
    x = _clean(rank_ics)
    if len(x) < min_days or not x.std(ddof=1) > 0:
        return None
    return float(x.mean() / x.std(ddof=1))


def max_drawdown(net: Sequence[float]) -> float:
    """Najgłębsze obsunięcie krzywej (1 + r) (wartość <= 0)."""
    x = np.nan_to_num(np.asarray(net, dtype=float))
    if not len(x):
        return 0.0
    equity = np.cumprod(1 + x)
    peak = np.maximum.accumulate(np.concatenate([[1.0], equity]))[1:]
    return float((equity / peak - 1).min())


def ic_rule(rank_ics: Sequence[Optional[float]], s: MonitorSettings) -> Optional[str]:
    """rank_ics - dzienne wartości od najstarszej; ocenia ostatnie ic_window_days."""
    window = _clean(rank_ics[-s.ic_window_days:])
    if len(window) < s.min_days:
        return None
    t = t_stat(window)
    if window.mean() < 0 and t is not None and t < s.ic_t_threshold:
        return f"real rank IC {window.mean():.4f} over {len(window)}d (t={t:.2f}) below zero"
    return None


def drawdown_rule(net: Sequence[float], backtest_sigma: Optional[float], s: MonitorSettings) -> Optional[str]:
    if backtest_sigma is None or not backtest_sigma > 0 or len(net) < s.dd_window_days:
        return None
    dd = max_drawdown(net[-s.dd_window_days:])
    limit = s.dd_sigma * backtest_sigma * math.sqrt(s.dd_window_days)
    if -dd > limit:
        return f"{s.dd_window_days}d drawdown {dd:.2%} deeper than {s.dd_sigma:g} sigma of backtest ({limit:.2%})"
    return None


def correlation_victims(correlations: Mapping[Tuple[int, int], float], scores: Mapping[int, Optional[float]],
                        max_corr: float) -> Dict[int, str]:
    """Para > max_corr -> odpada wzór z niższym score (remis: nowszy, czyli wyższe id). Wzór już odrzucony
    nie wypycha kolejnych."""
    victims: Dict[int, str] = {}
    for (a, b), corr in sorted(correlations.items(), key=lambda kv: -abs(kv[1] if kv[1] == kv[1] else 0)):
        if not corr == corr or abs(corr) <= max_corr or a in victims or b in victims:
            continue
        sa, sb = scores.get(a), scores.get(b)
        sa = -math.inf if sa is None else sa
        sb = -math.inf if sb is None else sb
        loser, winner = (a, b) if (sa, -a) < (sb, -b) else (b, a)
        victims[loser] = f"score correlation {corr:.2f} with formula #{winner} (kept: higher score)"
    return victims
