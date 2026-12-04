"""
Bramka regresji silnika badań: metryki baseline'ów (research.baselines.HAND_WRITTEN) na deterministycznym
panelu porównane z zapisanym snapshotem tests/unit/data/quant_golden.json.

- Liczby się zmieniły, a ENGINE_VERSION nie -> test pada z tabelą różnic. Zmiana mechaniki backtestu musi
  być świadoma: podbij ENGINE_VERSION (nowa seria wyników w bazie) i odśwież snapshot.
- ENGINE_VERSION podbity, snapshot stary -> test pada z prośbą o odświeżenie (różnice w komunikacie).
- Odświeżenie: QUANT_GOLDEN_UPDATE=1 python -m unittest tests.unit.test_quant_golden
  i commit pliku JSON razem ze zmianą silnika (diff JSON-a w PR pokazuje wpływ na każdy baseline).

Panel jest syntetyczny, ale z wadami prawdziwych danych: późny listing, delisting, dziury w świecach,
wypadanie z uniwersum, zmienny funding - żeby snapshot obejmował też te ścieżki kodu.
"""

import json
import math
import os
import unittest
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

from src.quant.formula import DSL_VERSION, compile_formula, evaluate
from src.quant.market_data import Panel
from src.quant.research import ENGINE_VERSION, HAND_WRITTEN, BacktestSettings, core_metrics, run_backtest
from src.quant.research.backtest import market_column
from src.quant.risk import FACTORS, ExposureCache, RiskSettings
from tests.unit.test_quant_research import synthetic_panel

SNAPSHOT = Path(__file__).parent / "data" / "quant_golden.json"
UPDATE_ENV = "QUANT_GOLDEN_UPDATE"
SETTINGS = {
    "default": BacktestSettings(),                                    # neutralizacja bety (jak produkcja)
    "all_factors": BacktestSettings(risk=RiskSettings(factors=tuple(FACTORS))),
    "plain": BacktestSettings(risk=RiskSettings(factors=())),
}
KEYS = ("n_periods", "ic_mean", "rank_ic_mean", "icir", "sharpe_net", "sharpe_gross", "annual_return",
        "max_drawdown", "turnover", "cost_annual", "funding_annual", "long_short_spread", "coverage")
RTOL, ATOL = 1e-6, 1e-9


def golden_panel() -> Panel:
    p = synthetic_panel(days=180, seed=11)
    rng = np.random.default_rng(2024)
    T, N = p.shape
    fields = {k: v.copy() for k, v in p.fields.items()}
    universe = p.universe.copy()
    day = 24

    def blank(rows, col):
        for v in fields.values():
            v[rows, col] = np.nan
        universe[rows, col] = False

    blank(slice(0, 40 * day), 5)                              # późny listing
    blank(slice(T - 30 * day, T), 7)                          # delisting
    universe[90 * day:120 * day, 3] = False                   # wypadnięcie z uniwersum (dane są)
    # pojedyncze brakujące świece w dwóch kontraktach (NaN w oknie = NaN wzoru, więc w każdym kontrakcie
    # wyzerowałyby pokrycie wzorów z oknem 720 h); BTC kompletny - to rynek dla bety
    holes = np.zeros((T, N), dtype=bool)
    holes[:, [2, 9]] = rng.random((T, 2)) < 0.003
    for v in fields.values():
        v[holes] = np.nan
    fields["funding"] = np.where(np.isnan(fields["funding"]), np.nan,
                                 rng.normal(1e-4, 2e-4, (T, N)))   # zmienny funding (+/-)
    return Panel(times=p.times, symbols=p.symbols, fields=fields, universe=universe)


def compute() -> Dict[str, Any]:
    panel = golden_panel()
    column = market_column(panel.symbols)
    results: Dict[str, Dict[str, Any]] = {}
    scores = {name: evaluate(compile_formula(text).node, panel) for name, text in HAND_WRITTEN}
    for label, settings in SETTINGS.items():
        cache = ExposureCache(panel, settings.risk)
        for name, score in scores.items():
            m = core_metrics(run_backtest(score, panel, settings, column, exposures=cache), settings.rebalance_hours)
            results[f"{label} | {name}"] = {k: m[k] for k in KEYS}
    return {"engine_version": ENGINE_VERSION, "dsl_version": DSL_VERSION, "results": results}


def _close(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return math.isclose(a, b, rel_tol=RTOL, abs_tol=ATOL)


def differences(expected: Dict[str, Any], actual: Dict[str, Any]) -> List[str]:
    rows = []
    for key in sorted(set(expected) | set(actual)):
        e, a = expected.get(key), actual.get(key)
        if e is None or a is None:
            rows.append(f"| {key} | {'missing' if e is None else 'present'} | "
                        f"{'missing' if a is None else 'present'} | |")
            continue
        for metric in KEYS:
            if not _close(e.get(metric), a.get(metric)):
                rows.append(f"| {key} | {metric}: {e.get(metric)} | {a.get(metric)} | |")
    return rows


class TestResearchGolden(unittest.TestCase):
    def test_baseline_metrics_match_snapshot(self):
        actual = compute()
        if os.getenv(UPDATE_ENV):
            SNAPSHOT.parent.mkdir(exist_ok=True)
            SNAPSHOT.write_text(json.dumps(actual, indent=1, sort_keys=True) + "\n")
            self.skipTest(f"snapshot written to {SNAPSHOT}")
        self.assertTrue(SNAPSHOT.exists(), f"no snapshot - run with {UPDATE_ENV}=1")
        expected = json.loads(SNAPSHOT.read_text())
        diff = differences(expected["results"], actual["results"])
        header = "| baseline | snapshot | now | |\n|---|---|---|---|\n"
        table = header + "\n".join(diff[:60]) + (f"\n... {len(diff) - 60} more" if len(diff) > 60 else "")
        if expected["engine_version"] != ENGINE_VERSION:
            self.fail(f"ENGINE_VERSION {expected['engine_version']} -> {ENGINE_VERSION}: refresh the snapshot "
                      f"({UPDATE_ENV}=1) and commit it with the engine change.\n{table}")
        if diff:
            self.fail(f"research results changed without an ENGINE_VERSION bump ({len(diff)} differences). "
                      f"Bump ENGINE_VERSION in src/quant/research/backtest.py if the change is intended, "
                      f"then refresh the snapshot ({UPDATE_ENV}=1).\n{table}")

    def test_snapshot_covers_every_baseline(self):
        """Nowy baseline bez odświeżonego snapshotu nie przejdzie po cichu."""
        if not SNAPSHOT.exists():
            self.skipTest("no snapshot yet")
        names = {key.split(" | ", 1)[1] for key in json.loads(SNAPSHOT.read_text())["results"]}
        self.assertEqual(sorted({n for n, _ in HAND_WRITTEN} - names), [])

    def test_differences_reports_changes(self):
        base = {"a": {k: 1.0 for k in KEYS}}
        self.assertEqual(differences(base, base), [])
        changed = {"a": {**base["a"], "sharpe_net": 1.01}}
        self.assertEqual(len(differences(base, changed)), 1)
        self.assertEqual(len(differences(base, {})), 1)
        self.assertEqual(differences({"a": {**base["a"], "icir": None}}, {"a": {**base["a"], "icir": None}}), [])


if __name__ == "__main__":
    unittest.main()
