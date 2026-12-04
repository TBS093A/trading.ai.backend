"""Metryki wyniku backtestu (sekcja 6 projektu) - czyste funkcje, wynik to słownik liczb (JSON)."""

import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import numpy as np

from .backtest import BacktestResult
from .stats import deflated_sharpe, newey_west_t, skew_kurt

HOURS_PER_YEAR = 24 * 365


def _f(x) -> Optional[float]:
    """float albo None (NaN / inf nie są poprawnym JSON-em)."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _nanmean(x: np.ndarray) -> float:
    x = x[~np.isnan(x)]
    return float(x.mean()) if len(x) else float("nan")


def _sharpe(x: np.ndarray) -> float:
    x = x[~np.isnan(x)]
    return float(x.mean() / x.std()) if len(x) > 1 and x.std() > 0 else float("nan")


def max_drawdown(net: np.ndarray) -> float:
    if not len(net):
        return float("nan")
    equity = np.cumprod(1 + net)
    peak = np.maximum.accumulate(np.concatenate([[1.0], equity]))[1:]
    return float((equity / peak - 1).min())


def core_metrics(r: BacktestResult, rebalance_hours: int) -> Dict[str, Any]:
    periods = HOURS_PER_YEAR / rebalance_hours
    sr = _sharpe(r.net)
    rank_ic = r.rank_ic[~np.isnan(r.rank_ic)]
    icir = float(rank_ic.mean() / rank_ic.std()) if len(rank_ic) > 1 and rank_ic.std() > 0 else float("nan")
    annual = _nanmean(r.net) * periods
    mdd = max_drawdown(r.net)
    return {
        "n_periods": int(len(r)),
        "ic_mean": _f(_nanmean(r.ic)),
        "rank_ic_mean": _f(_nanmean(r.rank_ic)),
        "icir": _f(icir),                                       # per okres rebalansu (nie roczne)
        "ic_t_stat": _f(newey_west_t(r.rank_ic)),
        "sharpe_net": _f(sr * math.sqrt(periods)),
        "sharpe_gross": _f(_sharpe(r.gross) * math.sqrt(periods)),
        "sr_period": _f(sr),
        "annual_return": _f(annual),
        "total_return": _f(np.prod(1 + r.net) - 1 if len(r) else float("nan")),
        "max_drawdown": _f(mdd),
        "calmar": _f(annual / abs(mdd) if mdd and mdd < 0 else float("nan")),
        "turnover": _f(_nanmean(r.turnover)),
        "cost_annual": _f(_nanmean(r.cost) * periods),
        "funding_annual": _f(_nanmean(r.funding) * periods),
        "long_short_spread": _f(_nanmean(r.spread)),
        "coverage": _f(_nanmean(r.coverage)),
        "ic_decay": {str(h): _f(_nanmean(v)) for h, v in r.decay.items()},
    }


def breakdown(r: BacktestResult, rebalance_hours: int) -> Dict[str, Any]:
    """Cięcia roczne i reżimy rynku - wzór, który zarabia tylko w jednym, jest oznaczany."""
    def short(sub: BacktestResult) -> Dict[str, Any]:
        m = core_metrics(sub, rebalance_hours)
        return {k: m[k] for k in ("n_periods", "sharpe_net", "rank_ic_mean")}

    years = np.array([datetime.fromtimestamp(t / 1000, tz=timezone.utc).year for t in r.times])
    by_year = {str(y): short(r.select(years == y)) for y in sorted(set(years.tolist()))}
    by_regime = {}
    if r.regime is not None:
        for label in ("up", "down", "side"):
            mask = r.regime == label
            if mask.any():
                by_regime[label] = short(r.select(mask))
    positive = [k for k, v in by_regime.items() if (v["sharpe_net"] or 0) > 0 and v["n_periods"] >= 30]
    return {"years": by_year, "regimes": by_regime,
            "single_regime": len(by_regime) > 1 and len(positive) == 1}


def with_deflated_sharpe(metrics: Dict[str, Any], r: BacktestResult, trials: Tuple[int, float]) -> Dict[str, Any]:
    """trials = (liczba różnych ocenionych wzorów łącznie z tym, wariancja ich sr_period)."""
    n_trials, var_trials = trials
    skew, kurt = skew_kurt(r.net)
    metrics = dict(metrics)
    metrics["deflated_sharpe"] = _f(deflated_sharpe(metrics["sr_period"] or float("nan"), len(r), skew, kurt,
                                                    n_trials, var_trials))
    metrics["n_trials"] = n_trials
    return metrics
