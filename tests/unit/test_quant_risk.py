"""Unit testy modelu ryzyka (src/quant/risk), neutralizacji score'u (portfolio.neutralize) i jej użycia w
backteście, budowie wag na żywo i zmiennej DSL resid_returns."""

import unittest

import numpy as np

from src.quant.formula import compile_formula, evaluate
from src.quant.market_data import Panel
from src.quant.portfolio import PortfolioSettings, build_targets, exposure, neutralize
from src.quant.research import BacktestSettings, ResearchSettings, run_backtest
from src.quant.research.backtest import HOUR_MS
from src.quant.risk import FACTORS, ExposureCache, RiskSettings, factor_exposures, parse_factors

START = 1_577_836_800_000
BETAS = np.array([1.0, 0.4, 0.7, 1.0, 1.3, 1.6, 1.9, 2.2, 2.5, 0.2, 1.1, 1.8])   # kolumna 0 = BTC
SYMBOLS = ("BTCUSDT",) + tuple(f"C{i:02d}USDT" for i in range(len(BETAS) - 1))


def beta_panel(days=90, seed=3, idio=0.002, market_sd=0.006):
    """Zwroty godzinowe r_i = beta_i * r_btc + szum własny; wolumen rośnie z numerem kolumny."""
    rng = np.random.default_rng(seed)
    T, N = days * 24, len(BETAS)
    m = rng.normal(0, market_sd, T)
    r = m[:, None] * BETAS[None, :] + rng.normal(0, idio, (T, N))
    r[:, 0] = m
    close = 100 * np.cumprod(1 + r, axis=0)
    open_ = np.vstack([close[:1] / (1 + r[:1]), close[:-1]])
    qv = 1e6 * (1 + np.arange(N))[None, :] * np.ones((T, 1))
    fields = {"open": open_, "close": close, "high": np.maximum(open_, close), "low": np.minimum(open_, close),
              "volume": qv / close, "quote_volume": qv, "trades": np.ones((T, N)),
              "taker_buy_quote_volume": qv / 2, "funding": np.zeros((T, N))}
    times = START + HOUR_MS * np.arange(T, dtype=np.int64)
    return Panel(times=times, symbols=SYMBOLS, fields=fields, universe=np.ones((T, N), dtype=bool))


class TestFactors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel = beta_panel()
        cls.t = len(cls.panel.times) - 1

    def test_market_beta_tracks_true_beta(self):
        raw = FACTORS["market"].raw(self.panel, self.t, RiskSettings())
        self.assertAlmostEqual(raw[0], 1.0, places=6)                       # BTC do siebie: beta 1
        self.assertGreater(np.corrcoef(raw, BETAS)[0, 1], 0.99)
        # Blume: 2/3 beta + 1/3 - beta 2.5 ściągnięta w stronę 1
        self.assertAlmostEqual(raw[8], 2 / 3 * 2.5 + 1 / 3, delta=0.1)

    def test_exposures_standardized_and_ordered_like_settings(self):
        X = factor_exposures(self.panel, self.t, RiskSettings(factors=("size", "market")))
        self.assertEqual(X.shape, (len(SYMBOLS), 2))
        self.assertAlmostEqual(X[:, 0].mean(), 0.0, places=9)
        self.assertTrue(np.all(np.diff(X[:, 0]) > 0))                       # size = log wolumenu, rośnie
        self.assertEqual(factor_exposures(self.panel, self.t, RiskSettings(factors=())).shape, (len(SYMBOLS), 0))

    def test_short_history_gives_zero_exposure(self):
        X = factor_exposures(self.panel, 24 * 5, RiskSettings(factors=("market", "volatility")))
        self.assertTrue(np.all(X == 0))                                     # < min_days -> średnia (0)

    def test_settings_validate_and_parse(self):
        with self.assertRaises(ValueError):
            RiskSettings(factors=("astrology",))
        self.assertEqual(parse_factors("market, size,market"), ("market", "size"))
        self.assertEqual(parse_factors("none"), ())
        self.assertEqual(parse_factors(None), ("market",))

    def test_cache_computes_each_row_once(self):
        cache = ExposureCache(self.panel, RiskSettings())
        a = cache.at(self.t)
        self.assertIs(cache.at(self.t), a)


class TestNeutralize(unittest.TestCase):
    def test_residual_orthogonal_and_zero_mean(self):
        rng = np.random.default_rng(1)
        X = rng.normal(size=(20, 2))
        score = 2 * X[:, 0] + rng.normal(size=20)
        score[3] = np.nan
        out = neutralize(score, X)
        ok = ~np.isnan(out)
        self.assertTrue(np.isnan(out[3]))
        self.assertAlmostEqual(out[ok].mean(), 0.0, places=9)
        np.testing.assert_allclose(X[ok].T @ out[ok], 0.0, atol=1e-9)

    def test_without_factors_it_is_a_demean(self):
        score = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        out = neutralize(score, np.zeros((6, 0)))
        self.assertAlmostEqual(out.sum(), 0.0)
        self.assertTrue(np.all(np.diff(out) > 0))
        few = np.array([1.0, 2.0, np.nan])
        np.testing.assert_array_equal(neutralize(few, np.ones((3, 1))), few)    # za mało kontraktów: bez zmian

    def test_pure_beta_bet_is_removed(self):
        X = np.linspace(-1.5, 1.5, 12)[:, None]
        out = neutralize(X[:, 0] * 3 + 1, X)                                # score = ekspozycja: nic nie zostaje
        np.testing.assert_allclose(out, 0.0, atol=1e-9)


class TestPortfolioNeutrality(unittest.TestCase):
    def test_build_targets_beta_neutral(self):
        panel = beta_panel()
        t = len(panel.times) - 1
        settings = PortfolioSettings(target_vol_annual=10.0, max_gross=1.0, max_weight=0.5)
        X = factor_exposures(panel, t, settings.risk)
        score = BETAS + np.random.default_rng(5).normal(0, 0.3, len(BETAS))  # sygnał skażony betą
        current = np.zeros(len(BETAS))
        plain = build_targets([score], [1.0], np.zeros((0, len(BETAS))), current, settings)
        neutral = build_targets([score], [1.0], np.zeros((0, len(BETAS))), current, settings, X)
        beta_plain, beta_neutral = abs(float(plain["weights"] @ BETAS)), abs(float(neutral["weights"] @ BETAS))
        self.assertGreater(beta_plain, 0.2)
        self.assertLess(beta_neutral, 0.1 * beta_plain)       # reszta = błąd estymacji bety z 30 dni
        self.assertAlmostEqual(float(neutral["weights"].sum()), 0.0, places=9)    # dalej neutralny dolarowo
        self.assertLess(abs(neutral["factor_exposure"]["market"]), 0.02)
        self.assertEqual(plain["factor_exposure"], {})

    def test_account_settings_round_trip_and_validation(self):
        s = PortfolioSettings.from_dict({"neutralize": ["market", "size"]})
        self.assertEqual(s.neutralize, ("market", "size"))
        self.assertEqual(s.as_dict()["neutralize"], ["market", "size"])
        self.assertEqual(PortfolioSettings.from_dict({}).neutralize, ("market",))
        self.assertEqual(PortfolioSettings.from_dict({"neutralize": "none"}).neutralize, ())
        with self.assertRaises(ValueError):
            PortfolioSettings.from_dict({"neutralize": ["moon_phase"]})

    def test_exposure_report(self):
        self.assertEqual(exposure(np.ones(3), np.zeros((3, 0))).shape, (0,))
        self.assertAlmostEqual(float(exposure(np.array([0.5, -0.5]), np.array([[1.0], [3.0]]))[0]), -1.0)


class TestBacktestNeutralization(unittest.TestCase):
    def test_beta_bet_has_no_edge_after_neutralization(self):
        """Wzór 'kupuj wysoką betę' w hossie wygląda na alfę; po neutralizacji bety jego wynik znika."""
        panel = beta_panel(days=120, market_sd=0.006)
        panel.fields["close"][:] = panel.fields["close"] * np.exp(
            np.linspace(0, 1.0, len(panel.times)))[:, None] ** BETAS[None, :]   # silny trend rynku
        panel.fields["open"][1:] = panel.fields["close"][:-1]
        beta_bet = evaluate(compile_formula("ts_corr(returns, btc_returns, 720) * ts_std(returns, 720)").node, panel)
        on = run_backtest(beta_bet, panel, BacktestSettings())
        off = run_backtest(beta_bet, panel, BacktestSettings(risk=RiskSettings(factors=())))
        valid = ~np.isnan(off.gross)
        self.assertGreater(np.nansum(off.gross[valid]), 0.05)
        self.assertLess(abs(np.nansum(on.gross[valid])), 0.5 * np.nansum(off.gross[valid]))

    def test_research_settings_from_env(self):
        self.assertEqual(ResearchSettings.from_env({}).backtest.risk.factors, ("market",))
        self.assertEqual(ResearchSettings.from_env({"QUANT_NEUTRALIZE": "none"}).backtest.risk.factors, ())
        self.assertEqual(ResearchSettings.from_env({"QUANT_NEUTRALIZE": "market,size"}).neutralize,
                         ("market", "size"))


class TestResidualReturns(unittest.TestCase):
    def test_residual_strips_market_move(self):
        panel = beta_panel(days=40, idio=0.0)                              # zwroty = dokładnie beta * rynek
        resid = evaluate(compile_formula("resid_returns").node, panel)
        last = resid[-1]
        np.testing.assert_allclose(last[0], 0.0, atol=1e-12)                # BTC: beta 1 -> nic nie zostaje
        # beta 2.5 -> po Blume 2/3*2.5 + 1/3 = 2.0 -> zostaje 0.5 ruchu rynku
        r_btc = panel.fields["close"][-1, 0] / panel.fields["close"][-2, 0] - 1
        self.assertAlmostEqual(last[8], 0.5 * r_btc, places=6)
        self.assertTrue(np.isnan(resid[100]).all())                        # okno 720 świec jeszcze niepełne

    def test_residual_momentum_compiles_with_warmup(self):
        c = compile_formula("rank(ts_sum(resid_returns, 720) / ts_std(resid_returns, 720))")
        self.assertGreaterEqual(c.complexity.warmup, 1400)                  # 720 na betę + 720 na okno


if __name__ == "__main__":
    unittest.main()
