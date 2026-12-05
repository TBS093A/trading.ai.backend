"""
Paper / konto vs model (sekcja 12 projektu): czy konto zarabia to, co obiecują jego wagi docelowe.

Dla okresu trzymania między dwoma rebalansami (prev -> at):
- model    = Σ w_prev · (close_at / close_prev - 1) - Σ w_prev · Σ funding   (wagi docelowe zapisane w prev,
             ceny z tych samych świec, których użył rebalans; long płaci dodatni funding)
- realized = kapitał przed handlem w `at` / kapitał po handlu w prev - 1   (opłaty i poślizg rebalansu prev są
             już w kapitale po handlu, więc oba wyniki dotyczą samego trzymania)
- diff     = realized - model

Rozjazd mówi o wszystkim, czego model nie widzi: pominięte zlecenia (min_trade_notional, zaokrąglenia),
częściowe wykonanie, inne ceny wypełnień niż zamknięcie świecy, błąd w księgowaniu pozycji albo fundingu.
Na paper diff powinien być ~0; na giełdzie to miara jakości wykonania. Czyste funkcje.
"""

import math
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence

import numpy as np

from ..market_data import settlement_rates

HOUR_MS = 3_600_000
TRACKED_STATUSES = ("done", "partial")      # rebalans 'skipped' / 'failed' nie zbudował portfela z wag


@dataclass(frozen=True)
class TrackingSettings:
    window: int = 7                  # ostatnie okresy do średniej rozjazdu
    alert_pct: float = 0.5           # średni |diff| w oknie (w % na okres) powyżej -> alert tracking.divergence
    min_periods: int = 3             # mniej okresów w oknie = bez alertu


def _close_at(panel: Any, row: int, j: int) -> float:
    col = panel.fields["close"][:row + 1, j]
    valid = np.flatnonzero(~np.isnan(col))
    return float(col[valid[-1]]) if len(valid) else math.nan


def period_tracking(weights: Dict[str, float], panel: Any, prev_bar_time: Optional[int], t: int,
                    prev_at: int, at: int, equity_after_prev: Optional[float],
                    equity_before: Optional[float]) -> Optional[Dict[str, Any]]:
    """Model vs realizacja dla okresu prev_at -> at. None, gdy brakuje danych do porównania."""
    if prev_bar_time is None or not equity_after_prev or equity_before is None:
        return None
    rows = np.flatnonzero(panel.times == prev_bar_time)
    if not len(rows):
        return None
    t0 = int(rows[0])
    col = {s: j for j, s in enumerate(panel.symbols)}
    close_times = panel.times + HOUR_MS
    settle = np.flatnonzero((close_times > prev_at) & (close_times <= at))
    rates = settlement_rates(panel)          # prawdziwe rozliczenia (8 h / 4 h / 1 h), 0 poza nimi
    price, funding, missing = 0.0, 0.0, []
    for sym, w in weights.items():
        j = col.get(sym)
        p0 = _close_at(panel, t0, j) if j is not None else math.nan
        p1 = _close_at(panel, t, j) if j is not None else math.nan
        if not (p0 > 0 and p1 > 0):
            missing.append(sym)
            continue
        price += w * (p1 / p0 - 1.0)
        # funding od ekspozycji w chwili rozliczenia (stała ilość: waga x cena rozliczenia / cena startu),
        # ta sama reguła co backtest i paper
        for row in settle:
            if rates[row, j]:
                funding -= w * float(rates[row, j]) * _close_at(panel, int(row), j) / p0
    model = price + funding
    realized = equity_before / equity_after_prev - 1.0
    return {"prev_at": prev_at, "model": model, "model_price": price, "model_funding": funding,
            "realized": realized, "diff": realized - model, "missing": missing}


def divergence(diffs: Sequence[Optional[float]], settings: TrackingSettings) -> Optional[Dict[str, Any]]:
    """Średni |diff| z ostatnich `window` okresów, gdy przekracza próg (w %); None = w normie."""
    recent = [d for d in list(diffs)[-settings.window:] if d is not None and not math.isnan(d)]
    if len(recent) < settings.min_periods:
        return None
    mean_abs = float(np.mean(np.abs(recent))) * 100
    if mean_abs <= settings.alert_pct:
        return None
    return {"mean_abs_diff_pct": round(mean_abs, 4), "periods": len(recent),
            "cumulative_diff_pct": round(float(np.sum(recent)) * 100, 4), "threshold_pct": settings.alert_pct}


def tracking_summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Raport z serii okresów (od najstarszego): skumulowany model vs realizacja, tracking error, korelacja."""
    model = np.array([r["model"] for r in rows], dtype=float)
    realized = np.array([r["realized"] for r in rows], dtype=float)
    out: Dict[str, Any] = {"periods": len(rows), "model_total": None, "realized_total": None,
                           "tracking_error": None, "mean_diff": None, "correlation": None}
    if not len(rows):
        return out
    diff = realized - model
    out.update(model_total=float(np.prod(1 + model) - 1), realized_total=float(np.prod(1 + realized) - 1),
               mean_diff=float(diff.mean()))
    if len(rows) > 1:
        out["tracking_error"] = float(diff.std(ddof=1))
        if model.std() > 0 and realized.std() > 0:
            out["correlation"] = float(np.corrcoef(model, realized)[0, 1])
    return out
