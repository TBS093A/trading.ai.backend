"""
Brak look-ahead w całym potoku (nie tylko w DSL-u - ten ma test_quant_formula.TestNoLookAhead):
ekspozycje na faktory (risk), neutralizacja, wagi i backtest. Podmiana wszystkich danych po wierszu k
(ceny, wolumen, funding, uniwersum) na szum nie może zmienić niczego, co silnik "wiedział" w chwili <= k.

Do tego zgodność backtest <-> egzekucja: dla jednego wzoru wagi z portfolio.build_targets (ścieżka konta)
są takie same jak wagi, z którymi backtest liczy wynik - inaczej paper mierzyłby inny portfel niż sito.
"""

import unittest

import numpy as np

from src.quant.formula import compile_formula, evaluate
from src.quant.market_data import Panel
from src.quant.portfolio import PortfolioSettings, build_targets
from src.quant.research import BacktestSettings, run_backtest
from src.quant.research.backtest import _exit_prices, market_column
from src.quant.risk import FACTORS, ExposureCache, RiskSettings, factor_exposures
from tests.unit.test_quant_research import synthetic_panel

ALL_FACTORS = RiskSettings(factors=tuple(FACTORS))
FORMULAS = (
    "rank(ts_sum(returns, 168))",
    "-rank(ts_sum(resid_returns, 24))",
    "rank(ts_sum(returns - btc_returns, 168))",
    "-rank(ts_corr(returns, btc_returns, 720) * ts_std(returns, 720))",
    "zscore(trades) * rank(quote_volume / ts_mean(quote_volume, 168))",
)
RESULT_SERIES = ("gross", "funding", "cost", "net", "turnover", "ic", "rank_ic", "spread", "coverage")


def perturb_after(panel: Panel, k: int, seed: int) -> Panel:
    """Wszystko po wierszu k zastąpione szumem (dodatnie ceny, ~20% brakujących świec, losowe uniwersum);
    wiersze <= k bez zmian. Brakujące świece łapią m.in. wybór kontraktów po istnieniu świecy wejścia."""
    rng = np.random.default_rng(seed)
    T, N = panel.shape
    missing = rng.random((T - k - 1, N)) < 0.2
    fields = {}
    for name, values in panel.fields.items():
        noisy = values.copy()
        future = rng.uniform(1, 1e3, noisy[k + 1:].shape) * (1 if name != "funding" else 1e-6)
        noisy[k + 1:] = np.where(missing, np.nan, future)
        fields[name] = noisy
    universe = panel.universe.copy()
    universe[k + 1:] = rng.random(universe[k + 1:].shape) < 0.5
    return Panel(times=panel.times, symbols=panel.symbols, fields=fields, universe=universe)


def known_by(result, times, k: int, hours: int) -> np.ndarray:
    """Rebalanse, których cały okres trzymania (do wiersza wyjścia) kończy się najpóźniej w wierszu k."""
    rows = np.searchsorted(times, result.times) - 1          # result.times = zamknięcie świecy sygnału
    return rows + 1 + hours <= k


class TestPipelineLookAhead(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel = synthetic_panel(days=90, seed=21)
        T = len(cls.panel.times)
        # wiersze sygnału rebalansu dziennego (świeca 23:00 UTC) - decyzja w chwili k też jest sprawdzana
        cls.cuts = (T // 2 // 24 * 24 - 1, (T - 10 * 24) // 24 * 24 - 1)

    def test_factor_exposures_use_only_the_past(self):
        for i, k in enumerate(self.cuts):
            other = perturb_after(self.panel, k, seed=i)
            for t in (k - 100, k - 1, k):
                np.testing.assert_array_equal(factor_exposures(self.panel, t, ALL_FACTORS),
                                              factor_exposures(other, t, ALL_FACTORS), err_msg=f"t={t}")

    def test_backtest_results_ignore_the_future(self):
        for settings in (BacktestSettings(), BacktestSettings(risk=ALL_FACTORS)):
            for i, k in enumerate(self.cuts):
                other = perturb_after(self.panel, k, seed=10 + i)
                column = market_column(self.panel.symbols)
                for text in FORMULAS:
                    node = compile_formula(text).node
                    base = run_backtest(evaluate(node, self.panel), self.panel, settings, column)
                    alt = run_backtest(evaluate(node, other), other, settings, column)
                    # decyzja (wagi docelowe) w każdym rebalansie z sygnałem do wiersza k włącznie - także t = k
                    signal_rows = np.searchsorted(self.panel.times, base.times) - 1
                    self.assertIn(k, signal_rows)          # cięcie w wierszu rebalansu: sprawdzamy też t = k
                    decided = signal_rows <= k
                    np.testing.assert_array_equal(base.weights[decided], alt.weights[decided],
                                                  err_msg=f"{text} weights k={k} {settings.risk.factors}")
                    # wykonanie (pozycje po dryfie, obrót) dzieje się po open[t+1] - znane, gdy t+1 <= k
                    executed = signal_rows < k
                    np.testing.assert_array_equal(base.turnover[executed], alt.turnover[executed])
                    np.testing.assert_array_equal(base.held[executed], alt.held[executed])
                    mask = known_by(base, self.panel.times, k, settings.rebalance_hours)
                    self.assertGreater(mask.sum(), 10)
                    np.testing.assert_array_equal(base.times[mask], alt.times[mask])
                    for name in RESULT_SERIES:
                        np.testing.assert_array_equal(getattr(base, name)[mask], getattr(alt, name)[mask],
                                                      err_msg=f"{text} {name} k={k} {settings.risk.factors}")

    def test_shared_exposure_cache_matches_fresh_one(self):
        """Sito i monitor współdzielą ExposureCache między wzorami - kolejność wzorów nic nie zmienia."""
        cache = ExposureCache(self.panel, ALL_FACTORS)
        settings = BacktestSettings(risk=ALL_FACTORS)
        for text in reversed(FORMULAS):
            score = evaluate(compile_formula(text).node, self.panel)
            shared = run_backtest(score, self.panel, settings, exposures=cache)
            fresh = run_backtest(score, self.panel, settings)
            np.testing.assert_array_equal(shared.net, fresh.net, err_msg=text)


class TestBacktestExecutionParity(unittest.TestCase):
    """Jeden wzór, alpha 1: wagi, które policzyłoby konto (build_targets przed vol targetingiem i limitem
    obrotu), dają dokładnie ten wynik brutto, który backtest zapisał dla tego rebalansu."""

    def test_account_weights_reproduce_backtest_gross(self):
        panel = synthetic_panel(days=90, seed=5)
        # zscore(...) ma wartości odstające - przed ENGINE_VERSION 3 wagi konta i backtestu się tu rozjeżdżały
        formulas = FORMULAS + ("zscore(trades) * 10 + ts_zscore(volume, 24)",)
        for risk in (RiskSettings(factors=()), ALL_FACTORS):
            settings = PortfolioSettings.from_dict({"neutralize": list(risk.factors)})
            backtest = BacktestSettings(risk=risk, weights=settings.weights)
            H, open_, close = backtest.rebalance_hours, panel.fields["open"], panel.fields["close"]
            for text in formulas:
                score = evaluate(compile_formula(text).node, panel)
                result = run_backtest(score, panel, backtest)
                rows = np.searchsorted(panel.times, result.times) - 1
                for r, t in list(enumerate(rows))[-20:]:
                    exposures = factor_exposures(panel, t, risk) if risk.factors else None
                    live = build_targets([score[t]], [1.0], np.zeros((0, len(panel.symbols))),
                                         np.zeros(len(panel.symbols)), settings, exposures)["raw"]
                    np.testing.assert_allclose(live, result.weights[r], rtol=0, atol=1e-15,
                                               err_msg=f"{text} t={t} factors={risk.factors}")
                    ret = _exit_prices(open_, close, t + 1, t + 1 + H) / open_[t + 1] - 1.0
                    self.assertAlmostEqual(float(np.sum(live * np.nan_to_num(ret))), result.gross[r], places=12,
                                           msg=f"{text} t={t} factors={risk.factors}")


if __name__ == "__main__":
    unittest.main()
