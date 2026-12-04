"""
Łączenie aktywnych wzorów w jeden portfel i vol targeting (sekcja 10 projektu, faza F4). Czyste funkcje.

Potok (Pipeline) dla jednej chwili rebalansu:
1. normalize  - score każdego wzoru: z-score przekrojowy, winsoryzacja +-3 (jak target_weights);
2. combine    - suma ważona alpha_k; alpha_k ~ max(ICIR_k z paper, 0), na starcie (brak historii) po równo;
3. neutralize - reszta z regresji na ekspozycje faktorów z `neutralize` (domyślnie beta do BTC);
                bez faktorów = zwykły demean (neutralize.py, shared kernel z backtestem);
4. weights    - target_weights: skalowanie do gross, limit max_weight (shared kernel z backtestem);
5. vol target - kowariancja z dziennych stóp zwrotu (lookback 30 dni, shrinkage Ledoit-Wolf) -> mnożnik
                target_vol / vol portfela, ucięty do [0, max_gross / gross];
6. constrain  - limit obrotu: ruch od bieżących wag skrócony proporcjonalnie do max_turnover (nie dotyczy
                pierwszego budowania portfela z zera).
"""

from dataclasses import dataclass
from typing import Dict, Optional, Sequence, Tuple

import numpy as np

from ..risk import RiskSettings, parse_factors
from ..risk import daily_returns as _daily_returns
from .neutralize import exposure, neutralize
from .weights import MIN_ASSETS, WINSOR_K, WeightSettings, target_weights

DAYS_PER_YEAR = 365


@dataclass(frozen=True)
class PortfolioSettings:
    gross_leverage: float = 1.0
    max_weight: float = 0.10
    target_vol_annual: float = 0.20
    vol_lookback_days: int = 30
    max_gross: float = 2.0             # vol targeting nie podniesie sumy |w| ponad to
    max_turnover: float = 0.5          # suma |dw| na rebalans
    min_trade_notional: float = 10.0   # USDT - mniejsze zlecenia są pomijane
    rebalance_hours: int = 24
    neutralize: Tuple[str, ...] = ("market",)   # faktory z risk.FACTORS; () = tylko neutralność dolarowa

    def __post_init__(self):
        RiskSettings(factors=tuple(self.neutralize))          # walidacja nazw faktorów (ValueError)

    @property
    def weights(self) -> WeightSettings:
        return WeightSettings(gross_leverage=self.gross_leverage, max_weight=self.max_weight)

    @property
    def risk(self) -> RiskSettings:
        return RiskSettings(factors=tuple(self.neutralize), lookback_days=self.vol_lookback_days)

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "PortfolioSettings":
        known = {k: v for k, v in (data or {}).items() if k in cls.__dataclass_fields__}
        if "neutralize" in known:
            known["neutralize"] = parse_factors(known["neutralize"])
        return cls(**known)

    def as_dict(self) -> Dict:
        out = {k: getattr(self, k) for k in self.__dataclass_fields__}
        out["neutralize"] = list(self.neutralize)
        return out


def normalize(score: np.ndarray) -> np.ndarray:
    """Z-score przekrojowy z winsoryzacją; NaN zostaje NaN. Za mało kontraktów -> same NaN."""
    score = np.asarray(score, dtype=float)
    out = np.full(score.shape, np.nan)
    ok = ~np.isnan(score)
    if ok.sum() < MIN_ASSETS:
        return out
    x = score[ok]
    std = x.std()
    if not std > 0:
        return out
    out[ok] = np.clip((x - x.mean()) / std, -WINSOR_K, WINSOR_K)
    return out


def formula_alphas(icirs: Sequence[Optional[float]]) -> np.ndarray:
    """Wagi wzorów ~ max(ICIR, 0); brak historii u wszystkich albo same <= 0 -> po równo (suma 1)."""
    n = len(icirs)
    if not n:
        return np.zeros(0)
    raw = np.array([max(float(v), 0.0) if v is not None and v == v else 0.0 for v in icirs])
    if raw.sum() <= 0:
        return np.full(n, 1.0 / n)
    return raw / raw.sum()


def combine_scores(scores: Sequence[np.ndarray], alphas: Sequence[float]) -> np.ndarray:
    """Suma ważona znormalizowanych score'ów. Kontrakt bez sygnału we wzorze nie dostaje jego składnika;
    kontrakt bez sygnału we wszystkich wzorach = NaN."""
    if not len(scores):
        return np.zeros(0)
    stacked = np.vstack([normalize(s) for s in scores])
    a = np.asarray(alphas, dtype=float)[:, None]
    present = ~np.isnan(stacked)
    total = np.where(present, stacked * a, 0.0).sum(axis=0)
    return np.where(present.any(axis=0), total, np.nan)


def portfolio_signal(scores: Sequence[np.ndarray], alphas: Sequence[float],
                     exposures: Optional[np.ndarray] = None) -> np.ndarray:
    """Sygnał, z którego powstają wagi: połączone score'y wzorów, po neutralizacji faktorów (exposures [N, K]).
    Jedno źródło dla backtestu (jeden wzór, alpha 1) i konta - paper ma mierzyć ten sam portfel co sito."""
    combined = combine_scores(scores, alphas)
    if len(combined) and exposures is not None:
        combined = neutralize(combined, exposures)
    return combined


def ledoit_wolf(returns: np.ndarray) -> np.ndarray:
    """Kowariancja z shrinkage do skalowanej jedynki (Ledoit & Wolf 2004). returns [T, N] bez NaN."""
    x = np.asarray(returns, dtype=float)
    t, n = x.shape
    x = x - x.mean(axis=0)
    sample = x.T @ x / t
    mu = np.trace(sample) / n
    target = mu * np.eye(n)
    d2 = ((sample - target) ** 2).sum()
    if d2 <= 0:
        return sample
    b2 = sum(((np.outer(row, row) - sample) ** 2).sum() for row in x) / t ** 2
    shrink = min(b2, d2) / d2
    return shrink * target + (1 - shrink) * sample


def portfolio_vol(weights: np.ndarray, returns: np.ndarray, periods_per_year: int = DAYS_PER_YEAR) -> float:
    """Roczna zmienność portfela z dziennych stóp zwrotu kontraktów z niezerową wagą (NaN -> 0)."""
    held = np.flatnonzero(weights != 0)
    if len(held) == 0 or returns.shape[0] < 3:
        return float("nan")
    r = np.nan_to_num(returns[:, held])
    cov = ledoit_wolf(r)
    w = weights[held]
    return float(np.sqrt(max(w @ cov @ w, 0.0) * periods_per_year))


def vol_target(weights: np.ndarray, returns: np.ndarray, settings: PortfolioSettings) -> Dict:
    """Skaluje wagi do docelowej zmienności. Brak danych o zmienności -> wagi bez zmian."""
    gross = float(np.abs(weights).sum())
    vol = portfolio_vol(weights, returns)
    if not gross or not vol == vol or vol <= 0:
        return {"weights": weights, "scale": 1.0, "vol_before": None}
    scale = min(settings.target_vol_annual / vol, settings.max_gross / gross)
    return {"weights": weights * scale, "scale": float(scale), "vol_before": vol}


def limit_turnover(target: np.ndarray, current: np.ndarray, max_turnover: float) -> np.ndarray:
    """Ruch od bieżących wag skrócony proporcjonalnie, tak by suma |dw| <= max_turnover."""
    delta = target - current
    turnover = float(np.abs(delta).sum())
    if turnover <= max_turnover or turnover == 0:
        return target
    return current + delta * (max_turnover / turnover)


def daily_returns(close: np.ndarray, times: np.ndarray, end_row: int, days: int) -> np.ndarray:
    """Dzienne stopy zwrotu [days, N] z close świec 1h co 24 wiersze, kończąc na end_row (risk.daily_returns)."""
    return _daily_returns(close, end_row, days)


def build_targets(scores: Sequence[np.ndarray], alphas: Sequence[float], returns: np.ndarray,
                  current: np.ndarray, settings: PortfolioSettings,
                  exposures: Optional[np.ndarray] = None) -> Dict:
    """Pełny potok: score'y wzorów -> (neutralizacja) -> wagi docelowe po vol targetingu i limicie obrotu.
    exposures [N, K] z risk.factor_exposures dla settings.risk; None = bez neutralizacji faktorów."""
    combined = portfolio_signal(scores, alphas, exposures)
    raw = target_weights(combined, settings.weights) if len(combined) else np.zeros(len(current))
    vt = vol_target(raw, returns, settings)
    # pierwsze budowanie portfela (brak pozycji) bez limitu obrotu - inaczej trwałoby kilka dni
    initial = not np.abs(current).sum() > 0
    final = vt["weights"] if initial else limit_turnover(vt["weights"], current, settings.max_turnover)
    factor_exposure = {}
    if exposures is not None and np.size(exposures):
        factor_exposure = {name: float(v) for name, v in zip(settings.neutralize, exposure(final, exposures))}
    return {"weights": final, "raw": raw, "scale": vt["scale"], "vol_before": vt["vol_before"],
            "turnover": float(np.abs(final - current).sum()),
            "turnover_wanted": float(np.abs(vt["weights"] - current).sum()),
            "factor_exposure": factor_exposure}
