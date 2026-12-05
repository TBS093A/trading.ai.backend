"""Unit testy modułów quant research i portfolio: wagi, backtest (przyczynowość, koszty, funding), statystyka,
protokół okien, sito i serwis z atrapami repozytorium i źródła paneli."""

import asyncio
import math
import unittest

import numpy as np

from src.quant.market_data import Panel
from src.quant.portfolio import MIN_ASSETS, WeightSettings, target_weights
from src.quant.research import (HAND_WRITTEN, BacktestSettings, CostModel, ResearchService, ResearchSettings,
                                Sieve, SieveContext, Thresholds, core_metrics, default_stages,
                                equity_curve, run_backtest, walk_forward)
from src.quant.research.backtest import HOUR_MS, BacktestResult, market_column, rankdata
from src.quant.research.baselines import random_candidates
from src.quant.research.protocol import DAY_MS, MaxMetric, MinMetric, SameSign
from src.quant.research.sieve import Candidate, first_universe_time
from src.quant.research.stats import deflated_sharpe, expected_max_sharpe, newey_west_t, norm_cdf, norm_ppf
from src.quant.formula import compile_formula
from src.quant.risk import RiskSettings

START = 1_577_836_800_000          # 2020-01-01 00:00 UTC
SYMBOLS = ("BTCUSDT",) + tuple(f"C{i:02d}USDT" for i in range(11))
# testy mechaniki silnika (koszty, funding, przyczynowość) - bez neutralizacji faktorów (test_quant_risk.py)
PLAIN = BacktestSettings(risk=RiskSettings(factors=()))


def synthetic_panel(days=420, seed=7, persistence=0.97, drift_sd=0.01, noise=0.005, funding=0.0001):
    """Ceny z dryfem mu (dzienny, AR(1)) + szum. Pole 'trades' = mu bieżącego dnia - zmienna przyczynowa
    i predykcyjna (dryf jutro ~ dryf dziś), 'volume' - czysty szum."""
    rng = np.random.default_rng(seed)
    N, T = len(SYMBOLS), days * 24
    mu = np.zeros((days, N))
    mu[0] = rng.normal(0, drift_sd, N)
    for d in range(1, days):
        mu[d] = persistence * mu[d - 1] + math.sqrt(1 - persistence ** 2) * rng.normal(0, drift_sd, N)
    hourly_mu = np.repeat(mu, 24, axis=0)
    r = hourly_mu / 24 + rng.normal(0, noise, (T, N))
    close = 100 * np.cumprod(1 + r, axis=0)
    open_ = np.vstack([close[:1] / (1 + r[:1]), close[:-1]])
    fields = {
        "open": open_, "close": close, "high": np.maximum(open_, close) * 1.001,
        "low": np.minimum(open_, close) * 0.999, "volume": rng.random((T, N)),
        "quote_volume": 1e6 * (1 + rng.random((T, N))), "taker_buy_quote_volume": 5e5 * np.ones((T, N)),
        "trades": hourly_mu, "funding": np.full((T, N), funding),
    }
    times = START + HOUR_MS * np.arange(T, dtype=np.int64)
    return Panel(times=times, symbols=SYMBOLS, fields=fields, universe=np.ones((T, N), dtype=bool))


def flat(p, price=100.0):
    """Ten sam panel ze stałymi cenami (pozycje nie dryfują, ekspozycja = waga)."""
    for name in ("open", "high", "low", "close"):
        p.fields[name][:] = price
    return p


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ─────────── portfolio ───────────

class TestWeights(unittest.TestCase):
    def test_market_neutral_gross_and_cap(self):
        w = target_weights(np.arange(20, dtype=float), WeightSettings(gross_leverage=1.0, max_weight=0.08))
        self.assertAlmostEqual(w.sum(), 0.0, places=9)
        self.assertAlmostEqual(np.abs(w).sum(), 1.0, places=6)
        self.assertLessEqual(np.abs(w).max(), 0.08 + 1e-9)
        self.assertTrue(np.all(np.diff(w) >= -1e-12))          # monotoniczne względem score'u

    def test_too_few_assets_means_flat(self):
        scores = np.full(10, np.nan)
        scores[:MIN_ASSETS - 1] = [1, 2, 3, 4]
        self.assertTrue(np.all(target_weights(scores) == 0))

    def test_nan_gets_zero_weight(self):
        scores = np.array([1, 2, np.nan, 4, 5, 6, 7], dtype=float)
        self.assertEqual(target_weights(scores)[2], 0.0)

    def test_constant_scores_flat(self):
        self.assertTrue(np.all(target_weights(np.ones(8)) == 0))


# ─────────── backtest ───────────

class TestBacktest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel = synthetic_panel(days=120)

    def test_rankdata_ties(self):
        np.testing.assert_allclose(rankdata(np.array([3.0, 1.0, 3.0, 2.0])), [3.5, 1, 3.5, 2])

    def test_rebalance_at_midnight_and_entry_next_open(self):
        score = self.panel.fields["trades"]
        r = run_backtest(score, self.panel, BacktestSettings(), market_column(SYMBOLS))
        self.assertTrue(np.all(r.times % DAY_MS == 0))
        self.assertEqual(len(r), 118)                         # pierwszy rebalans + brak wyjścia dla ostatniego

    def test_lookahead_is_impossible(self):
        """Score = stopa zwrotu świecy sygnału t (znana na zamknięciu t) nie może dać IC ~ 1, a score
        z przyszłości (świeca t+1, na której otwieramy) - daje. Wejście po open[t+1], nie close[t]."""
        p = synthetic_panel(days=120, drift_sd=0.0)
        close, open_ = p.fields["close"], p.fields["open"]
        past = close / open_ - 1
        future = np.vstack([open_[25:] / open_[1:-24] - 1, np.full((25, len(SYMBOLS)), np.nan)])
        ic_past = np.nanmean(run_backtest(past, p, PLAIN).rank_ic)
        ic_future = np.nanmean(run_backtest(future, p, PLAIN).rank_ic)
        self.assertLess(abs(ic_past), 0.1)
        self.assertGreater(ic_future, 0.95)

    def test_constant_signal_pays_costs_once(self):
        """Ceny stoją, funding 0: stały sygnał handluje przy otwarciu, potem tylko raz dociąga wagi po tym,
        jak koszt otwarcia zmniejszył kapitał (pozycje są większe względem niego)."""
        p = synthetic_panel(days=60, funding=0.0)
        for name in ("open", "high", "low", "close"):
            p.fields[name][:] = 100.0
        score = np.tile(np.arange(len(SYMBOLS), dtype=float), (len(p.times), 1))
        settings = BacktestSettings(costs=CostModel(fee=0.001, slippage=0.0), risk=RiskSettings(factors=()))
        r = run_backtest(score, p, settings)
        self.assertAlmostEqual(r.turnover[0], 1.0, places=6)
        self.assertAlmostEqual(r.cost[0], 0.001, places=9)
        self.assertAlmostEqual(r.turnover[1], 1.0 / 0.999 - 1.0, places=9)
        self.assertTrue(np.all(r.turnover[2:] < 2e-6))      # dalej już tylko koszt od kosztu (rząd 1e-6)

    def test_missing_entry_keeps_position_and_opens_nothing(self):
        p = synthetic_panel(days=60, funding=0.0)
        score = np.tile(np.arange(len(SYMBOLS), dtype=float), (len(p.times), 1))
        base = run_backtest(score, p, PLAIN)
        rows = np.searchsorted(p.times, base.times) - 1
        held_j = int(np.flatnonzero(base.held[0] > 0)[0])
        open_ = p.fields["open"].copy()
        open_[rows[0] + 1, held_j] = np.nan            # 1. rebalans: nie da się otworzyć pozycji
        open_[rows[5] + 1, held_j] = np.nan            # 6. rebalans: nie da się zmienić pozycji
        p2 = Panel(p.times, p.symbols, {**p.fields, "open": open_}, p.universe)
        r = run_backtest(score, p2, PLAIN)
        self.assertNotEqual(r.weights[0, held_j], 0.0)  # cel był, ale zlecenie nie przeszło
        self.assertEqual(r.held[0, held_j], 0.0)
        # 6. rebalans: zostaje pozycja po dryfie, wyceniona od ostatniego close; obrót bez tego kontraktu
        i, close, H = 5, p.fields["close"], PLAIN.rebalance_hours
        prev = rows[i - 1]
        exit_prev = open_[prev + 1 + H].copy()
        exit_prev[held_j] = close[rows[i], held_j]           # brak open wyjścia -> ostatnie close okresu
        ret_prev = exit_prev / open_[prev + 1] - 1.0
        drift = r.held[i - 1] * (1.0 + ret_prev) / (1.0 + r.net[i - 1])
        self.assertAlmostEqual(r.held[i, held_j], drift[held_j], places=12)
        others = np.arange(len(SYMBOLS)) != held_j
        self.assertAlmostEqual(r.turnover[i], float(np.abs(r.held[i] - drift)[others].sum()), places=9)
        own = r.held[i, held_j] * (open_[rows[i] + 1 + H, held_j] / close[rows[i], held_j] - 1.0)
        traded = np.sum((r.held[i] * (open_[rows[i] + 1 + H] / open_[rows[i] + 1] - 1.0))[others])
        self.assertAlmostEqual(r.gross[i], own + traded, places=12)

    def test_funding_follows_real_settlements(self):
        """Kontrakty rozliczane co 1 h, 4 h i 8 h: funding = waga wykonana x suma stawek z rozliczeń;
        long płaci dodatnią stawkę, short ją dostaje. Ceny stoją, więc ekspozycja przy rozliczeniu = waga
        (zmienną cenę pokrywa test zgodności z paper w test_quant_portfolio_execution)."""
        p = flat(synthetic_panel(days=40, funding=0.0))
        T = len(p.times)
        hours = (p.times // HOUR_MS + 1) % 24                       # godzina zamknięcia świecy
        settled = np.full((T, len(SYMBOLS)), np.nan)
        period = {0: 1, 1: 4, 2: 8, 11: 1, 10: 4, 9: 8}             # shorty (dół rankingu) i longi (góra)
        for j, every in period.items():
            settled[hours % every == 0, j] = 0.0002
        p2 = Panel(p.times, p.symbols, {**p.fields, "funding_settled": settled}, p.universe)
        score = np.tile(np.arange(len(SYMBOLS), dtype=float), (T, 1))
        r = run_backtest(score, p2, PLAIN)
        per_day = np.zeros(len(SYMBOLS))
        for j, every in period.items():
            per_day[j] = 0.0002 * 24 / every
        np.testing.assert_allclose(r.funding, -(r.held * per_day).sum(axis=1), rtol=1e-9, atol=1e-15)
        self.assertTrue((r.held[:, 11] > 0).all() and (r.held[:, 0] < 0).all())   # long i short w teście
        # pierwszy rebalans (bez dryfu): wkład longa co 1 h ujemny, shorta co 1 h dodatni
        self.assertAlmostEqual(-r.held[0, 11] * per_day[11] - r.held[0, 0] * per_day[0], 0.0, places=12)

    def test_turnover_is_measured_from_drifted_positions(self):
        """Stały sygnał przy ruchomych cenach: obrót = dociągnięcie pozycji po dryfie do wag docelowych."""
        score = np.tile(np.arange(len(SYMBOLS), dtype=float), (len(self.panel.times), 1))
        settings = BacktestSettings(costs=CostModel(fee=0.001, slippage=0.0), risk=RiskSettings(factors=()))
        r = run_backtest(score, self.panel, settings)
        self.assertAlmostEqual(r.turnover[0], 1.0, places=6)
        H = settings.rebalance_hours
        rows = np.searchsorted(self.panel.times, r.times) - 1
        open_ = self.panel.fields["open"]
        for i in range(1, len(r.times)):
            prev, t = rows[i - 1], rows[i]
            ret = open_[prev + 1 + H] / open_[prev + 1] - 1.0
            drift = r.held[i - 1] * (1.0 + ret) / (1.0 + r.net[i - 1])
            self.assertAlmostEqual(r.turnover[i], float(np.abs(r.held[i] - drift).sum()), places=9)
            self.assertEqual(t, prev + H)
        self.assertTrue((r.turnover[1:] > 0).all())
        self.assertTrue((r.turnover[1:] < r.turnover[0]).all())

    def test_funding_long_pays_short_receives(self):
        """Funding dodatni i jednakowy, ceny stoją: portfel neutralny (suma wag 0) płaci tyle, ile dostaje."""
        p = flat(synthetic_panel(days=60, funding=0.001))
        score = np.tile(np.arange(len(SYMBOLS), dtype=float), (len(p.times), 1))
        r = run_backtest(score, p, PLAIN)
        np.testing.assert_allclose(r.funding, 0.0, atol=1e-12)
        long_only = p.fields["funding"].copy()
        long_only[:, :6] = 0.0                                  # płacą tylko kontrakty z górnej połowy
        p2 = Panel(p.times, p.symbols, {**p.fields, "funding": long_only}, p.universe)
        r2 = run_backtest(score, p2, PLAIN)
        # 3 rozliczenia na dobę, longi (górna połowa, 0.5 gross) płacą 0.001 każde
        np.testing.assert_allclose(r2.funding, -0.5 * 0.001 * 3, rtol=1e-6)

    def test_universe_excludes_assets(self):
        p = synthetic_panel(days=60)
        universe = p.universe.copy()
        universe[:, 6:] = False
        p2 = Panel(p.times, p.symbols, p.fields, universe)
        from src.quant.formula import evaluate
        score = evaluate(compile_formula("rank(trades)").node, p2)
        r = run_backtest(score, p2)
        self.assertTrue(np.allclose(r.coverage, 1.0))
        self.assertTrue(np.all(np.isnan(score[:, 6:])))


# ─────────── statystyka ───────────

class TestStats(unittest.TestCase):
    def test_norm_ppf_inverts_cdf(self):
        for p in (0.001, 0.02, 0.3, 0.5, 0.9, 0.999):
            self.assertAlmostEqual(norm_cdf(norm_ppf(p)), p, places=8)

    def test_deflated_sharpe_falls_with_trials(self):
        one = deflated_sharpe(0.1, 500, 0.0, 3.0, 1, 0.0)
        many = deflated_sharpe(0.1, 500, 0.0, 3.0, 1000, 0.003)
        self.assertGreater(one, 0.95)
        self.assertLess(many, one)
        self.assertEqual(expected_max_sharpe(1, 0.01), 0.0)

    def test_newey_west_on_iid(self):
        x = np.random.default_rng(1).normal(0.1, 1.0, 2000)
        t = newey_west_t(x)
        self.assertAlmostEqual(t, x.mean() / (x.std() / math.sqrt(len(x))), delta=0.5)

    def test_core_metrics_json_safe(self):
        p = synthetic_panel(days=40)
        r = run_backtest(np.full(p.fields["close"].shape, np.nan), p)
        m = core_metrics(r, 24)
        self.assertIsNone(m["sharpe_net"])
        self.assertEqual(m["coverage"], 0.0)


# ─────────── protokół ───────────

class TestProtocol(unittest.TestCase):
    def test_walk_forward(self):
        as_of = START + 400 * DAY_MS
        p = walk_forward(START, as_of)
        self.assertEqual(p.dev.end, as_of - 210 * DAY_MS)
        self.assertEqual(p.validation.start, p.dev.end)
        self.assertEqual(p.validation.end, as_of - 90 * DAY_MS)
        self.assertEqual(p.holdout.start, p.validation.end)

    def test_specs_report_reasons(self):
        spec = MinMetric("dev", "sharpe_net", 1.0) & MaxMetric("dev", "turnover", 0.6)
        failures = spec.failures({"dev": {"sharpe_net": 0.4, "turnover": 0.9}})
        self.assertEqual(len(failures), 2)
        self.assertIn("sharpe_net", failures[0])
        self.assertEqual(spec.failures({"dev": {"sharpe_net": 1.5, "turnover": 0.2}}), [])
        self.assertEqual(len(MinMetric("dev", "icir", 0.1).failures({"dev": {"icir": None}})), 1)

    def test_same_sign(self):
        spec = SameSign("rank_ic_mean", "dev", "validation")
        self.assertEqual(spec.failures({"dev": {"rank_ic_mean": 0.03}, "validation": {"rank_ic_mean": 0.01}}), [])
        self.assertEqual(len(spec.failures({"dev": {"rank_ic_mean": 0.03},
                                            "validation": {"rank_ic_mean": -0.01}})), 1)


# ─────────── sito ───────────

class TestSieve(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel = synthetic_panel(days=420)

    def ctx(self):
        as_of = int(self.panel.times[-1]) + HOUR_MS
        return SieveContext(inputs=self.panel, periods=walk_forward(START, as_of), settings=BacktestSettings(),
                            thresholds=Thresholds(), data_start=first_universe_time(self.panel))

    def test_predictive_formula_is_validated(self):
        ctx = self.ctx()
        c = Candidate("rank(trades)")
        verdict = Sieve(default_stages(ctx.thresholds)).evaluate(c, ctx)
        self.assertEqual(verdict.outcome, "validated", verdict.reason)
        self.assertGreater(c.metrics["dev"]["rank_ic_mean"], 0.1)
        self.assertGreater(c.metrics["dev"]["deflated_sharpe"], 0.95)
        self.assertIn("years", c.metrics["dev"]["breakdown"])

    def test_noise_is_rejected_at_dev(self):
        ctx = self.ctx()
        sieve = Sieve(default_stages(Thresholds(max_turnover=10.0)))
        verdict = sieve.evaluate(Candidate("rank(ts_mean(volume, 24))"), ctx)
        self.assertEqual((verdict.outcome, verdict.stage), ("rejected", "dev"))
        # szum zmienia ranking codziennie - z domyślnym progiem odpada już na obrocie
        verdict = Sieve(default_stages(Thresholds())).evaluate(Candidate("rank(ts_mean(volume, 12))"), ctx)
        self.assertEqual(verdict.stage, "sanity")
        self.assertIn("turnover", verdict.reason)

    def test_parse_error_and_duplicate(self):
        ctx = self.ctx()
        sieve = Sieve(default_stages(ctx.thresholds))
        self.assertEqual(sieve.evaluate(Candidate("rank(close"), ctx).stage, "parse")
        self.assertEqual(sieve.evaluate(Candidate("rank(trades)"), ctx).outcome, "validated")
        dup = sieve.evaluate(Candidate("rank( trades )"), ctx)
        self.assertEqual((dup.stage, dup.reason), ("dedupe", "duplicate of an already evaluated formula"))

    def test_dev_starts_after_warmup(self):
        ctx = self.ctx()
        c = Candidate("rank(ts_mean(trades, 720))")
        Sieve(default_stages(ctx.thresholds)).evaluate(c, ctx)
        # pierwszy pełny score: świeca 719 (720 świec okna), rebalans na jej zamknięciu
        self.assertEqual(c.compiled.complexity.warmup, 719)
        self.assertEqual(c.metrics["dev"]["start"], START + 720 * HOUR_MS)
        self.assertEqual(c.metrics["dev"]["n_periods"], len(c.result.between(START + 720 * HOUR_MS,
                                                                              c.metrics["dev"]["end"], 24)))
        self.assertGreater(c.metrics["dev"]["coverage"], 0.99)

    def test_window_takes_rebalances_by_exit_time(self):
        # #25: a rebalance opened before a boundary and closed after it belongs to neither window
        H = 24
        times = np.array([0, 24, 48]) * HOUR_MS
        n = len(times)
        res = BacktestResult(times=times, gross=np.ones(n), funding=np.zeros(n), cost=np.zeros(n), net=np.ones(n),
                             turnover=np.zeros(n), ic=np.zeros(n), rank_ic=np.zeros(n), spread=np.zeros(n),
                             coverage=np.ones(n), decay={4: np.ones(n), 168: np.ones(n)})
        hours = lambda r: [int(t // HOUR_MS) for t in r.times]   # noqa: E731
        dev = res.between(0, 36 * HOUR_MS, H)           # 24 -> 48 crosses the boundary at 36
        self.assertEqual(hours(dev), [0])
        val = res.between(36 * HOUR_MS, 96 * HOUR_MS, H)
        self.assertEqual(hours(val), [48])               # 24 starts before the window
        edge = res.between(0, 48 * HOUR_MS, H)           # exit exactly on the boundary = next window's price
        self.assertEqual(hours(edge), [0])
        self.assertTrue(np.isnan(edge.decay[168]).all())  # a week after the window - not observed in it
        self.assertEqual(list(edge.decay[4]), [1.0])
        self.assertEqual(hours(res.between(0, 49 * HOUR_MS, H)), [0, 24])

    def test_window_ignores_prices_from_its_end_on(self):
        """Dane od chwili end włącznie (open pierwszej świecy następnego okna i dalej) nie zmieniają wyniku,
        IC, decay ani kapitału okna."""
        p = synthetic_panel(days=60)
        score = np.tile(np.arange(len(SYMBOLS), dtype=float), (len(p.times), 1))
        base = run_backtest(score, p, PLAIN)
        end = int(base.times[20])                                   # granica = chwila rebalansu
        first = int(np.searchsorted(p.times, end))                 # świeca o open_time = end
        fields = {k: v.copy() for k, v in p.fields.items()}
        rng = np.random.default_rng(3)
        for name in ("open", "high", "low", "close"):
            fields[name][first:] *= rng.uniform(0.5, 1.5, fields[name][first:].shape)
        fields["funding"][first:] = 0.01
        alt = run_backtest(score, Panel(p.times, p.symbols, fields, p.universe), PLAIN)
        a, b = base.between(int(base.times[0]), end, PLAIN.rebalance_hours), \
            alt.between(int(alt.times[0]), end, PLAIN.rebalance_hours)
        self.assertGreater(len(a), 10)
        for name in ("times", "gross", "funding", "cost", "net", "turnover", "ic", "rank_ic"):
            np.testing.assert_array_equal(getattr(a, name), getattr(b, name), err_msg=name)
        for h in a.decay:
            np.testing.assert_array_equal(a.decay[h], b.decay[h], err_msg=f"decay {h}")
        np.testing.assert_array_equal(equity_curve(a.times, a.net), equity_curve(b.times, b.net))

    def test_baselines_and_random_compile(self):
        for _, text in HAND_WRITTEN:
            compile_formula(text)
        self.assertEqual(len(HAND_WRITTEN), 17)
        first, second = random_candidates(5, seed=3), random_candidates(5, seed=3)
        self.assertEqual(first, second)
        for _, text in first:
            compile_formula(text)


# ─────────── serwis ───────────

class FakePanels:
    def __init__(self, panel):
        self.full = panel
        self.requested = None

    async def first_bar_time(self):
        return int(self.full.times[0])

    async def panel(self, start, end, symbols=None):
        self.requested = (start, end)
        rows = (self.full.times >= start) & (self.full.times <= end)
        return Panel(self.full.times[rows], self.full.symbols, {k: v[rows] for k, v in self.full.fields.items()},
                     self.full.universe[rows])


class MemoryResearchRepo:
    def __init__(self):
        self.runs_ = {}
        self.trials_ = []
        self.backtests_ = []

    async def create_run(self, generator, as_of, params, created_at):
        run_id = len(self.runs_) + 1
        self.runs_[run_id] = {"id": run_id, "generator": generator, "status": "running"}
        return run_id

    async def finish_run(self, run_id, status, n_proposed, n_valid, n_validated, summary, error, finished_at):
        self.runs_[run_id].update(status=status, n_proposed=n_proposed, n_valid=n_valid,
                                  n_validated=n_validated, error=error)

    async def ledger(self, engine_version=None):
        out = {}
        for t in self.trials_:
            if t["formula_hash"] and t["stage"] != "dedupe" and engine_version in (None, t["engine_version"]):
                out[t["formula_hash"]] = t["sr_period"]
        return out

    async def trial_hashes(self):
        return {t["formula_hash"] for t in self.trials_ if t["formula_hash"] and t["stage"] != "dedupe"}

    async def record_trial(self, trial):
        self.trials_.append({**trial, "id": len(self.trials_) + 1})
        return len(self.trials_)

    async def save_backtests(self, rows):
        self.backtests_.extend(rows)

    async def trial_stats(self):
        groups = {}
        for t in self.trials_:
            key = (t["generator"], t["outcome"], t["stage"])
            groups[key] = groups.get(key, 0) + 1
        return {"trials": len(self.trials_), "formulas": len({t["formula_hash"] for t in self.trials_}),
                "groups": [{"generator": g, "outcome": o, "stage": s, "n": n} for (g, o, s), n in groups.items()]}


class TestResearchService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel = synthetic_panel(days=420)
        cls.now = int(cls.panel.times[-1]) + HOUR_MS

    def service(self):
        return ResearchService(FakePanels(self.panel), MemoryResearchRepo(), ResearchSettings())

    def test_holdout_is_never_loaded(self):
        s = self.service()
        run(s.backtest_formula("rank(trades)", self.now))
        _, end = s.panels.requested
        self.assertLess(end, self.now - 60 * DAY_MS)

    def test_baseline_run_records_every_trial(self):
        s = self.service()
        n = len(HAND_WRITTEN)
        report = run(s.run("baseline", self.now))
        self.assertEqual(report["candidates"], n)
        self.assertEqual(len(s.repo.trials_), n)
        self.assertEqual(s.repo.runs_[1]["status"], "done")
        self.assertEqual(sum(report["rejected_at"].values()), n)
        self.assertEqual({b["period"] for b in s.repo.backtests_}, {"dev", "validation"})
        # ponowny przebieg baseline'ów: nowe próby, ale N (różne wzory) bez zmian
        run(s.run("baseline", self.now))
        self.assertEqual(len(s.repo.trials_), 2 * n)
        self.assertEqual(len(run(s.repo.ledger())), n)

    def test_random_run_dedupes_against_ledger(self):
        s = self.service()
        run(s.run("random", self.now, n=4, seed=11))
        report = run(s.run("random", self.now, n=4, seed=11))
        self.assertEqual(report["rejected_at"], {"dedupe": 4})
        stats = run(s.trial_stats())
        self.assertEqual(stats["generators"]["random"]["trials"], 8)

    def test_ledger_is_per_engine_version(self):
        """#27: wzór oceniony tylko starszą wersją silnika dostaje nową ocenę, oceniony bieżącą - dedupe;
        N prób (deflated Sharpe) liczy oba, a stara próba zostaje w bazie."""
        from src.quant.research import ENGINE_VERSION
        s = self.service()
        run(s.run("random", self.now, n=2, seed=11))               # dwa wzory w bieżącej wersji
        old, current = s.repo.trials_[0], s.repo.trials_[1]
        old["engine_version"] = ENGINE_VERSION - 1                   # pierwszy ocenił tylko poprzedni silnik
        old["sr_period"] = 99.0                                      # Sharpe starej wersji nie wchodzi do księgi
        ctx_ledgers = run(s._ledgers())
        self.assertEqual(set(ctx_ledgers["ledger"]), {current["formula_hash"]})
        self.assertEqual(ctx_ledgers["history"], {old["formula_hash"], current["formula_hash"]})
        report = run(s.run("random", self.now, n=2, seed=11))
        stages = {t["formula_hash"]: t["stage"] for t in s.repo.trials_[2:]}
        self.assertNotEqual(stages[old["formula_hash"]], "dedupe")   # nowa ocena v-bieżąca
        self.assertEqual(stages[current["formula_hash"]], "dedupe")
        self.assertEqual(report["n_trials"], 2)
        self.assertEqual(s.repo.trials_[0]["engine_version"], ENGINE_VERSION - 1)   # historia do audytu
        self.assertNotIn(99.0, run(s.repo.ledger(ENGINE_VERSION)).values())

    def test_adhoc_parse_error_is_a_trial(self):
        s = self.service()
        result = run(s.backtest_formula("rank(", self.now))
        self.assertEqual(result["stage"], "parse")
        self.assertEqual(s.repo.trials_[0]["generator"], "adhoc")
        self.assertIsNone(s.repo.trials_[0]["formula_hash"])

    def test_equity_curve_thinning(self):
        times = np.arange(1000, dtype=np.int64)
        curve = equity_curve(times, np.full(1000, 0.001), points=100)
        self.assertLessEqual(len(curve), 101)
        self.assertEqual(curve[-1][0], 999)
        self.assertAlmostEqual(curve[-1][1], 1.001 ** 1000, places=4)
        self.assertEqual(equity_curve(times[:0], np.array([])), [])


if __name__ == "__main__":
    unittest.main()
