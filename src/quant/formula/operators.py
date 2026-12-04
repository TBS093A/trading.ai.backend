"""
Rejestr operatorów DSL-a (table-driven): jedno źródło prawdy dla parsera, walidatora, ewaluatora,
GET /quant/dsl i promptu LLM-a. Nowy operator = wpis w OPERATORS + implementacja + test referencyjny.

Implementacje: impl(ctx, *args) -> ndarray [T, N]; argumenty to macierze albo liczby (okna, stałe).
Zasady:
- szeregi czasowe (ts_*) patrzą wyłącznie wstecz; każde okno liczone niezależnie (sliding window), więc
  wartość w wierszu t nie zależy od tego, gdzie zaczyna się panel - backtest i produkcja liczą to samo;
- NaN w oknie daje NaN (bez cichego pomijania luk);
- przekrojowe (cs) liczą się tylko po kontraktach z uniwersum w danym wierszu, poza nim wynik to NaN;
- żadna implementacja nie modyfikuje argumentów (ewaluator współdzieli wyniki poddrzew).
"""

from typing import Dict, Optional, Tuple

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .spec import ArgType, OperatorSpec

S, NUM, W, EXP, SC = ArgType.SERIES, ArgType.NUMERIC, ArgType.WINDOW, ArgType.EXPONENT, ArgType.SCALAR
NAN = np.nan
CS_CELLS = 4_000_000          # maks. komórek tablicy porównań w rank (pamięć ~ 4 MB na tablicę bool)


class EvalContext:
    def __init__(self, universe: np.ndarray):
        self.universe = universe


# ─────────── pomocnicze ───────────

def _windows(x: np.ndarray, d: int) -> Optional[np.ndarray]:
    """Widok [T-d+1, N, d] (bez kopii) albo None, gdy historia krótsza niż okno."""
    if x.shape[0] < d:
        return None
    return sliding_window_view(x, d, axis=0)


def _pad(values: Optional[np.ndarray], d: int, like: np.ndarray) -> np.ndarray:
    out = np.full(like.shape, NAN)
    if values is not None:
        out[d - 1:] = values
    return out


def _rolling(x: np.ndarray, d: int, fn) -> np.ndarray:
    w = _windows(x, d)
    return _pad(None if w is None else fn(w), d, x)


def _nan_where(cond: np.ndarray, values: np.ndarray) -> np.ndarray:
    return np.where(cond, NAN, values)


# ─────────── elementwise ───────────

def op_add(ctx, a, b): return a + b
def op_sub(ctx, a, b): return a - b
def op_mul(ctx, a, b): return a * b
def op_div(ctx, a, b): return _nan_where(np.asarray(b) == 0, a / np.where(np.asarray(b) == 0, 1.0, b))
def op_neg(ctx, x): return -x
def op_abs(ctx, x): return np.abs(x)
def op_sign(ctx, x): return np.sign(x)
def op_log(ctx, x): return _nan_where(~(x > 0), np.log(np.where(x > 0, x, 1.0)))
def op_sqrt(ctx, x): return _nan_where(~(x >= 0), np.sqrt(np.where(x >= 0, x, 0.0)))


def op_pow(ctx, x, k):
    return op_sqrt(ctx, x) if k == 0.5 else np.power(x, k)


def op_min(ctx, a, b): return np.minimum(a, b)
def op_max(ctx, a, b): return np.maximum(a, b)
def op_clip(ctx, x, lo, hi): return np.clip(x, lo, hi)


def _compare(fn):
    def impl(ctx, a, b):
        a, b = np.broadcast_arrays(np.asarray(a, dtype=float), np.asarray(b, dtype=float))
        return _nan_where(np.isnan(a) | np.isnan(b), fn(a, b).astype(float))
    return impl


op_gt, op_lt, op_ge, op_le = (_compare(np.greater), _compare(np.less), _compare(np.greater_equal),
                              _compare(np.less_equal))


def op_where(ctx, cond, a, b):
    cond, a, b = np.broadcast_arrays(np.asarray(cond, float), np.asarray(a, float), np.asarray(b, float))
    return _nan_where(np.isnan(cond), np.where(cond > 0, a, b))


# ─────────── szeregi czasowe (oś T, tylko wstecz) ───────────

def op_delay(ctx, x, d):
    out = np.full(x.shape, NAN)
    out[d:] = x[:-d]
    return out


def op_delta(ctx, x, d): return x - op_delay(ctx, x, d)


# Redukcje na widoku okien (add/min/max.reduce) nie kopiują danych. Operacje, które na widoku
# materializowałyby tablicę [T, N, d] (dla d = 720 to gigabajty), liczone są z momentów
# (średnie kroczące x, x^2, x^3, x*y) albo pętlą po przesunięciach - pamięć O(T x N).

def _rolling_mean(x, d): return _rolling(x, d, lambda w: w.mean(axis=-1))


def op_ts_mean(ctx, x, d): return _rolling_mean(x, d)
def op_ts_sum(ctx, x, d): return _rolling(x, d, lambda w: w.sum(axis=-1))
def op_ts_min(ctx, x, d): return _rolling(x, d, lambda w: w.min(axis=-1))
def op_ts_max(ctx, x, d): return _rolling(x, d, lambda w: w.max(axis=-1))


def _rolling_var(x, d):
    mean = _rolling_mean(x, d)
    return mean, np.maximum(_rolling_mean(x * x, d) - mean * mean, 0.0)


def op_ts_std(ctx, x, d): return np.sqrt(_rolling_var(x, d)[1])


def op_ts_zscore(ctx, x, d):
    mean, var = _rolling_var(x, d)
    std = np.sqrt(var)
    return _nan_where(~(std > 0), (x - mean) / np.where(std > 0, std, 1.0))


def op_ts_skew(ctx, x, d):
    mean, var = _rolling_var(x, d)
    m3 = _rolling_mean(x ** 3, d) - 3 * mean * _rolling_mean(x * x, d) + 2 * mean ** 3
    std = np.sqrt(var)
    return _nan_where(~(std > 0), m3 / np.where(std > 0, std, 1.0) ** 3)


def _pair(x, y):
    return np.broadcast_arrays(np.asarray(x, float), np.asarray(y, float))


def op_ts_cov(ctx, x, y, d):
    x, y = _pair(x, y)
    return _rolling_mean(x * y, d) - _rolling_mean(x, d) * _rolling_mean(y, d)


def op_ts_corr(ctx, x, y, d):
    x, y = _pair(x, y)
    cov = op_ts_cov(ctx, x, y, d)
    denom = np.sqrt(_rolling_var(x, d)[1] * _rolling_var(y, d)[1])
    return _nan_where(~(denom > 0), cov / np.where(denom > 0, denom, 1.0))


def _lags(x, d):
    """(k, x przesunięte o k świec) dla k = 0..d-1; wiersze bez pełnej historii to NaN."""
    for k in range(d):
        yield k, op_delay(None, x, k) if k else x


def op_ts_rank(ctx, x, d):
    """Pozycja bieżącej wartości w oknie: 0 = najniższa, 1 = najwyższa."""
    below = np.zeros(x.shape)
    has_nan = np.zeros(x.shape, dtype=bool)
    for k, lagged in _lags(x, d):
        has_nan |= np.isnan(lagged)
        if k:
            below += lagged < x
    return _nan_where(has_nan, below / (d - 1))


def _ts_arg(x, d, better):
    best = np.array(x, dtype=float, copy=True)
    since = np.zeros(x.shape)
    has_nan = np.isnan(x)
    for k, lagged in _lags(x, d):
        if not k:
            continue
        has_nan |= np.isnan(lagged)
        newer_wins = better(lagged, best)        # remis: wygrywa nowsza świeca (mniejsze k)
        best = np.where(newer_wins, lagged, best)
        since = np.where(newer_wins, k, since)
    return _nan_where(has_nan, since)


def op_ts_argmax(ctx, x, d):
    """Ile świec temu było maksimum okna (0 = teraz)."""
    return _ts_arg(x, d, np.greater)


def op_ts_argmin(ctx, x, d):
    return _ts_arg(x, d, np.less)


def _weighted(x, weights):
    """sum_k weights[k] * x[t - k]; weights[0] dotyczy bieżącej świecy."""
    out = np.zeros(x.shape)
    for k, lagged in _lags(x, len(weights)):
        out += weights[k] * lagged
    return out


def op_ts_decay_linear(ctx, x, d):
    weights = np.arange(d, 0, -1, dtype=float)
    return _weighted(x, weights / weights.sum())


def ema_length(d: int) -> int:
    return 3 * d


def op_ema(ctx, x, d):
    """EMA z alpha = 2 / (d + 1) obcięta do 3d świec (wagi znormalizowane) - skończona pamięć, więc
    wartość nie zależy od początku panelu (pełna EMA rekurencyjna zależałaby)."""
    if d == 1:
        return np.array(x, dtype=float, copy=True)
    alpha = 2.0 / (d + 1)
    weights = (1 - alpha) ** np.arange(ema_length(d), dtype=float)
    return _weighted(x, weights / weights.sum())


# ─────────── przekrojowe (oś N, w jednym wierszu, tylko uniwersum) ───────────

def _cs_input(ctx, x) -> np.ndarray:
    x = np.broadcast_to(np.asarray(x, float), ctx.universe.shape)
    return np.where(ctx.universe, x, NAN)


def op_rank(ctx, x):
    """Ranking przekrojowy 0..1 (remisy: średnia pozycja); jeden kontrakt w wierszu = 0.5."""
    x = _cs_input(ctx, x)
    out = np.full(x.shape, NAN)
    chunk = max(1, CS_CELLS // max(1, x.shape[1] ** 2))     # porównania parami: [chunk, N, N]
    for start in range(0, x.shape[0], chunk):
        c = x[start:start + chunk]
        valid = ~np.isnan(c)
        n = valid.sum(axis=1, keepdims=True)
        less = (c[:, None, :] < c[:, :, None]).sum(axis=2)        # ile wartości mniejszych (NaN się nie liczą)
        equal = (c[:, None, :] == c[:, :, None]).sum(axis=2)      # ile równych (łącznie z sobą)
        pos = less + (equal - 1) / 2.0
        ranked = np.where(n > 1, pos / np.maximum(n - 1, 1), 0.5)
        out[start:start + chunk] = np.where(valid, ranked, NAN)
    return out


def _cs_stats(x):
    count = (~np.isnan(x)).sum(axis=1, keepdims=True)
    safe = np.where(count > 0, count, 1)
    mean = np.where(count > 0, np.nansum(x, axis=1, keepdims=True) / safe, NAN)
    var = np.nansum((x - mean) ** 2, axis=1, keepdims=True) / safe
    return mean, np.sqrt(var), count


def op_zscore(ctx, x):
    x = _cs_input(ctx, x)
    mean, std, _ = _cs_stats(x)
    return _nan_where(np.broadcast_to(~(std > 0), x.shape), (x - mean) / np.where(std > 0, std, 1.0))


def op_demean(ctx, x):
    x = _cs_input(ctx, x)
    mean, _, _ = _cs_stats(x)
    return x - mean


def op_scale(ctx, x):
    """Suma wartości bezwzględnych w wierszu = 1."""
    x = _cs_input(ctx, x)
    total = np.nansum(np.abs(x), axis=1, keepdims=True)
    return _nan_where(np.broadcast_to(total == 0, x.shape), x / np.where(total == 0, 1.0, total))


def op_winsorize(ctx, x, k):
    x = _cs_input(ctx, x)
    mean, std, _ = _cs_stats(x)
    return np.clip(x, mean - k * std, mean + k * std)


# ─────────── walidacja stałych ───────────

def _check_clip(values: Tuple[float, ...]) -> Optional[str]:
    lo, hi = values
    return None if lo < hi else "clip: lo must be lower than hi"


def _check_winsorize(values: Tuple[float, ...]) -> Optional[str]:
    return None if 0 < values[0] <= 10 else "winsorize: k must be in (0, 10]"


def _lookback(d: int) -> int:
    return d - 1


def _spec(name, kind, args, impl, doc, **kw) -> OperatorSpec:
    if kind == "ts" and "lookback" not in kw:
        kw["lookback"] = _lookback
    return OperatorSpec(name=name, kind=kind, args=args, impl=impl, doc=doc, **kw)


OPERATORS: Dict[str, OperatorSpec] = {o.name: o for o in [
    # elementwise
    _spec("add", "elementwise", (NUM, NUM), op_add, "a + b", infix="+", commutative=True, associative=True),
    _spec("sub", "elementwise", (NUM, NUM), op_sub, "a - b", infix="-"),
    _spec("mul", "elementwise", (NUM, NUM), op_mul, "a * b", infix="*", commutative=True, associative=True),
    _spec("div", "elementwise", (NUM, NUM), op_div, "a / b (division by zero gives NaN)", infix="/"),
    _spec("neg", "elementwise", (S,), op_neg, "-x", infix="-"),
    _spec("abs", "elementwise", (S,), op_abs, "absolute value"),
    _spec("sign", "elementwise", (S,), op_sign, "-1, 0 or 1"),
    _spec("log", "elementwise", (S,), op_log, "natural log (x <= 0 gives NaN)"),
    _spec("sqrt", "elementwise", (S,), op_sqrt, "square root (x < 0 gives NaN)"),
    _spec("pow", "elementwise", (S, EXP), op_pow, "x ** k, k in {0.5, 2, 3}"),
    _spec("min", "elementwise", (NUM, NUM), op_min, "elementwise minimum", commutative=True),
    _spec("max", "elementwise", (NUM, NUM), op_max, "elementwise maximum", commutative=True),
    _spec("clip", "elementwise", (S, SC, SC), op_clip, "clip(x, lo, hi), lo < hi", check_scalars=_check_clip),
    _spec("gt", "elementwise", (NUM, NUM), op_gt, "a > b as 1 / 0", infix=">"),
    _spec("lt", "elementwise", (NUM, NUM), op_lt, "a < b as 1 / 0", infix="<"),
    _spec("ge", "elementwise", (NUM, NUM), op_ge, "a >= b as 1 / 0", infix=">="),
    _spec("le", "elementwise", (NUM, NUM), op_le, "a <= b as 1 / 0", infix="<="),
    _spec("where", "elementwise", (S, NUM, NUM), op_where, "where(cond, a, b): a where cond > 0, else b"),
    # szeregi czasowe
    _spec("delay", "ts", (S, W), op_delay, "value d candles ago", min_window=1, lookback=lambda d: d),
    _spec("delta", "ts", (S, W), op_delta, "x - delay(x, d)", min_window=1, lookback=lambda d: d),
    _spec("ts_mean", "ts", (S, W), op_ts_mean, "mean of the last d candles"),
    _spec("ts_sum", "ts", (S, W), op_ts_sum, "sum of the last d candles"),
    _spec("ts_std", "ts", (S, W), op_ts_std, "standard deviation of the last d candles"),
    _spec("ts_min", "ts", (S, W), op_ts_min, "minimum of the last d candles"),
    _spec("ts_max", "ts", (S, W), op_ts_max, "maximum of the last d candles"),
    _spec("ts_rank", "ts", (S, W), op_ts_rank, "position of the current value in the last d candles, 0..1"),
    _spec("ts_zscore", "ts", (S, W), op_ts_zscore, "(x - ts_mean) / ts_std over the last d candles"),
    _spec("ts_argmax", "ts", (S, W), op_ts_argmax, "candles since the maximum of the last d candles"),
    _spec("ts_argmin", "ts", (S, W), op_ts_argmin, "candles since the minimum of the last d candles"),
    _spec("ts_corr", "ts", (S, S, W), op_ts_corr, "correlation of x and y over the last d candles"),
    _spec("ts_cov", "ts", (S, S, W), op_ts_cov, "covariance of x and y over the last d candles"),
    _spec("ts_skew", "ts", (S, W), op_ts_skew, "skewness of the last d candles"),
    _spec("ts_decay_linear", "ts", (S, W), op_ts_decay_linear, "linearly weighted mean, newest weighs most"),
    _spec("ema", "ts", (S, W), op_ema, "exponential moving average, alpha = 2/(d+1), truncated to 3d candles",
          min_window=1, lookback=lambda d: ema_length(d) - 1 if d > 1 else 0),
    # przekrojowe
    _spec("rank", "cs", (S,), op_rank, "cross-sectional rank 0..1 among assets in the universe"),
    _spec("zscore", "cs", (S,), op_zscore, "cross-sectional z-score"),
    _spec("demean", "cs", (S,), op_demean, "x minus the cross-sectional mean"),
    _spec("scale", "cs", (S,), op_scale, "x divided by the cross-sectional sum of |x|"),
    _spec("winsorize", "cs", (S, SC), op_winsorize, "clip to mean +- k * std across assets, 0 < k <= 10",
          check_scalars=_check_winsorize),
]}

INFIX_BINARY: Dict[str, str] = {o.infix: o.name for o in OPERATORS.values() if o.infix and len(o.args) == 2}
