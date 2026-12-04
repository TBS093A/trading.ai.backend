"""
Score'y wzoru -> wagi docelowe portfela (sekcja 10 projektu). Czyste funkcje, shared kernel: ta sama
funkcja liczy wagi w backteście (research) i na żywo (execution, F4).

Kroki dla jednego wiersza (chwila rebalansu):
1. tylko kontrakty z poprawnym score'em (NaN = brak pozycji);
2. z-score przekrojowy, winsoryzacja do +-3 odchyleń;
3. demean - neutralność rynkowa (suma wag ~ 0);
4. skalowanie do gross_leverage (suma |w|);
5. limit |w| <= max_weight (nadwyżka rozdzielana na pozostałe pozycje tej samej strony).

Vol targeting i łączenie wielu wzorów dochodzą w F4.
"""

from dataclasses import dataclass

import numpy as np

MIN_ASSETS = 5          # mniej kontraktów z sygnałem = brak pozycji (ranking przekrojowy bez sensu)
WINSOR_K = 3.0


@dataclass(frozen=True)
class WeightSettings:
    gross_leverage: float = 1.0      # suma |w|; 1.0 = 50% long + 50% short
    max_weight: float = 0.10         # maks. udział jednego kontraktu


def _cap_side(w: np.ndarray, side: np.ndarray, cap: float, target: float) -> np.ndarray:
    """Obcina wagi jednej strony do cap i rozdziela nadwyżkę proporcjonalnie na nieobcięte."""
    w = w.copy()
    for _ in range(50):
        over = side & (np.abs(w) > cap + 1e-12)
        if not over.any():
            break
        w[over] = np.sign(w[over]) * cap
        free = side & ~over & (np.abs(w) < cap - 1e-12)
        missing = target - np.abs(w[side]).sum()
        if not free.any() or missing <= 1e-12:
            break
        w[free] *= 1 + missing / np.abs(w[free]).sum()
    return w


def target_weights(scores: np.ndarray, settings: WeightSettings = WeightSettings()) -> np.ndarray:
    """scores [N] -> wagi [N] (0 dla kontraktów bez sygnału)."""
    scores = np.asarray(scores, dtype=float)
    weights = np.zeros(scores.shape)
    valid = ~np.isnan(scores)
    if valid.sum() < MIN_ASSETS:
        return weights
    x = scores[valid]
    std = x.std()
    if not std > 0:
        return weights
    z = np.clip((x - x.mean()) / std, -WINSOR_K, WINSOR_K)
    z = z - z.mean()
    total = np.abs(z).sum()
    if not total > 0:
        return weights
    w = z / total * settings.gross_leverage
    half = settings.gross_leverage / 2
    w = _cap_side(w, w > 0, settings.max_weight, min(half, settings.max_weight * (w > 0).sum()))
    w = _cap_side(w, w < 0, settings.max_weight, min(half, settings.max_weight * (w < 0).sum()))
    weights[valid] = w
    return weights


def weights_matrix(scores: np.ndarray, settings: WeightSettings = WeightSettings()) -> np.ndarray:
    """scores [R, N] -> wagi [R, N], wiersz po wierszu."""
    return np.vstack([target_weights(row, settings) for row in scores]) if len(scores) else np.zeros(scores.shape)
