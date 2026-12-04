"""
Statystyka bez scipy: rozkład normalny, t-stat z korektą Newey-West, deflated Sharpe ratio.

Deflated Sharpe (Bailey & López de Prado, 2014): prawdopodobieństwo, że prawdziwy Sharpe > 0, gdy
najlepszy wynik wybrano spośród N prób. Oczekiwany maksymalny Sharpe N prób przy prawdziwym SR = 0:
    SR0 = sqrt(V) * ((1 - g) * Phi^-1(1 - 1/N) + g * Phi^-1(1 - 1/(N e))),  g = stała Eulera-Mascheroniego
    DSR = Phi((SR - SR0) * sqrt(T - 1) / sqrt(1 - skew * SR + (kurt - 1) / 4 * SR^2))
SR, V (wariancja Sharpe'ów prób) i T w jednostkach jednego okresu (nie rocznych).
"""

import math
from typing import Optional

import numpy as np

EULER_GAMMA = 0.5772156649015329


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_ppf(p: float) -> float:
    """Odwrotność dystrybuanty N(0,1) (Acklam, błąd względny < 1.2e-9)."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be in (0, 1)")
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02, 1.383577518672690e+02,
         -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02, 6.680131188771972e+01,
         -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00, -2.549732539343734e+00,
         4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00)
    low = 0.02425
    if p < low:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > 1 - low:
        return -norm_ppf(1 - p)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
           (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


def newey_west_t(x: np.ndarray, lags: Optional[int] = None) -> float:
    """t-stat średniej z wariancją Newey-West (autokorelacja IC między kolejnymi okresami)."""
    x = np.asarray(x, dtype=float)
    x = x[~np.isnan(x)]
    n = len(x)
    if n < 3:
        return float("nan")
    lags = int(math.floor(4 * (n / 100.0) ** (2.0 / 9.0))) if lags is None else lags
    c = x - x.mean()
    var = (c @ c) / n
    for j in range(1, min(lags, n - 1) + 1):
        var += 2 * (1 - j / (lags + 1)) * (c[j:] @ c[:-j]) / n
    if not var > 0:
        return float("nan")
    return float(x.mean() / math.sqrt(var / n))


def expected_max_sharpe(n_trials: int, var_trials: float) -> float:
    if n_trials < 2 or not var_trials > 0:
        return 0.0
    return math.sqrt(var_trials) * ((1 - EULER_GAMMA) * norm_ppf(1 - 1.0 / n_trials)
                                    + EULER_GAMMA * norm_ppf(1 - 1.0 / (n_trials * math.e)))


def deflated_sharpe(sr: float, n_obs: int, skew: float, kurt: float, n_trials: int, var_trials: float) -> float:
    """sr, var_trials per okres; kurt = kurtoza (nie nadwyżkowa, normalny = 3)."""
    if n_obs < 3 or not math.isfinite(sr):
        return float("nan")
    sr0 = expected_max_sharpe(n_trials, var_trials)
    denom = 1 - skew * sr + (kurt - 1) / 4.0 * sr * sr
    if not denom > 0:
        return float("nan")
    return norm_cdf((sr - sr0) * math.sqrt(n_obs - 1) / math.sqrt(denom))


def skew_kurt(x: np.ndarray):
    x = np.asarray(x, dtype=float)
    x = x[~np.isnan(x)]
    if len(x) < 3 or not x.std() > 0:
        return 0.0, 3.0
    z = (x - x.mean()) / x.std()
    return float((z ** 3).mean()), float((z ** 4).mean())
