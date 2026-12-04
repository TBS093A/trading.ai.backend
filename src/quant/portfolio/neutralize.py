"""
Neutralizacja score'u względem faktorów ryzyka - krok potoku portfela między combine a target_weights
(sekcja 10, krok 3; sekcja 20.7). Shared kernel: backtest (research) i rebalans (execution) wołają tę samą
funkcję, więc sito ocenia dokładnie ten sygnał, którym potem handlujemy.

Score jest standaryzowany (z-score, winsoryzacja +-3) i zastępowany resztą z przekrojowej regresji
OLS na [1, X]. Reszta ma średnią 0 (neutralność dolarowa, jak demean) i zerową kowariancję z każdą
kolumną X, więc wagi proporcjonalne do niej mają zerową ekspozycję na faktory (np. beta portfela do
BTC = 0). Limit max_weight w target_weights może tę neutralność lekko naruszyć - raport ekspozycji
(`exposure`) pokazuje, ile zostało.
"""

import numpy as np

from .weights import MIN_ASSETS, WINSOR_K


def neutralize(score: np.ndarray, exposures: np.ndarray) -> np.ndarray:
    """score [N] (NaN = brak sygnału), exposures [N, K] -> reszta [N] (NaN tam, gdzie score był NaN).
    K = 0 albo za mało kontraktów na regresję -> sam z-score z demean (zachowanie sprzed neutralizacji)."""
    score = np.asarray(score, dtype=float)
    out = np.full(score.shape, np.nan)
    valid = ~np.isnan(score)
    if valid.sum() < MIN_ASSETS:
        return score.copy()
    x = score[valid]
    std = x.std()
    if not std > 0:
        return score.copy()
    z = np.clip((x - x.mean()) / std, -WINSOR_K, WINSOR_K)
    X = np.asarray(exposures, dtype=float)[valid] if np.size(exposures) else np.zeros((len(z), 0))
    X = X[:, X.std(axis=0) > 1e-12] if X.shape[1] else X         # kolumny stałe (brak danych) nic nie wnoszą
    if X.shape[1] and len(z) > X.shape[1] + 2:
        design = np.column_stack([np.ones(len(z)), X])
        coef, *_ = np.linalg.lstsq(design, z, rcond=None)
        out[valid] = z - design @ coef
    else:
        out[valid] = z - z.mean()
    return out


def exposure(weights: np.ndarray, exposures: np.ndarray) -> np.ndarray:
    """Ekspozycja portfela na każdy faktor: X^T w (dla faktora 'market' przy surowej becie to beta portfela)."""
    if not np.size(exposures):
        return np.zeros(0)
    return np.asarray(exposures, dtype=float).T @ np.nan_to_num(np.asarray(weights, dtype=float))
