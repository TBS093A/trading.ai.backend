"""
Unit testy DSL-a wzorów (src/quant/formula, faza F1) - czyste, tylko numpy.

Najważniejszy test: brak look-ahead dla 1000 losowych poprawnych wzorów - podmiana wszystkich danych
po chwili t (i uniwersum) na szum nie zmienia ani jednej wartości wyniku do t włącznie. Do tego
niezależność od początku panelu (backtest i produkcja liczą to samo), operatory względem prostych
implementacji referencyjnych w pętli, parser z pozycjami błędów, walidacja, kanonizacja.
"""

import random
import unittest
from types import SimpleNamespace

import numpy as np

from src.quant.formula import (LIMITS, VARIABLES, Call, Const, FormulaError, Var, canonicalize, compile_formula,
                               dsl_spec, evaluate, fingerprint, parse, random_formula, render, validate)
from src.quant.formula.operators import OPERATORS, EvalContext

FIELDS = ("open", "high", "low", "close", "volume", "quote_volume", "trades", "taker_buy_quote_volume", "funding")


def make_inputs(T=240, N=6, seed=0, nan_rate=0.01, symbols=None):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, (T, N)), axis=0))
    fields = {
        "close": close, "open": close * (1 + rng.normal(0, 0.002, (T, N))),
        "high": close * 1.01, "low": close * 0.99,
        "volume": rng.uniform(1, 100, (T, N)), "quote_volume": rng.uniform(100, 1e4, (T, N)),
        "trades": rng.integers(1, 500, (T, N)).astype(float),
        "funding": rng.normal(0, 1e-4, (T, N)),
    }
    fields["taker_buy_quote_volume"] = fields["quote_volume"] * rng.uniform(0, 1, (T, N))
    for name in FIELDS:
        holes = rng.random((T, N)) < nan_rate
        fields[name] = np.where(holes, np.nan, fields[name])
    universe = rng.random((T, N)) < 0.85
    symbols = tuple(symbols or ["BTCUSDT"] + [f"S{i}USDT" for i in range(1, N)])
    return SimpleNamespace(fields=fields, universe=universe, symbols=symbols)


def perturb_after(inputs, t, seed):
    rng = np.random.default_rng(seed)
    fields = {}
    for name, values in inputs.fields.items():
        noisy = values.copy()
        noisy[t + 1:] = rng.normal(0, 1e3, noisy[t + 1:].shape)
        fields[name] = noisy
    universe = inputs.universe.copy()
    universe[t + 1:] = rng.random(universe[t + 1:].shape) < 0.5
    return SimpleNamespace(fields=fields, universe=universe, symbols=inputs.symbols)


def slice_from(inputs, k):
    return SimpleNamespace(fields={n: v[k:] for n, v in inputs.fields.items()}, universe=inputs.universe[k:],
                           symbols=inputs.symbols)


def used(node, kind) -> set:
    """Nazwy operatorów (kind=Call) albo zmiennych (kind=Var) w drzewie."""
    own = {node.op if kind is Call else node.name} if isinstance(node, kind) else set()
    return own.union(*(used(a, kind) for a in getattr(node, "args", ())))


def ev(text, inputs):
    return evaluate(compile_formula(text).node, inputs)


def ctx_all(shape):
    return EvalContext(np.ones(shape, dtype=bool))


class TestNoLookAhead(unittest.TestCase):
    """Właściwość z sekcji 17 projektu: wartość w chwili t zależy wyłącznie od danych do t."""

    def test_random_formulas_ignore_the_future(self):
        rng = random.Random(1234)
        inputs = make_inputs(T=200, N=5)
        checked, ops, variables = 0, set(), set()
        for i in range(1000):
            node = random_formula(rng, max_depth=4, windows=(1, 2, 3, 6, 12, 24, 48))
            t = rng.randrange(20, 190)
            base = evaluate(node, inputs)
            other = evaluate(node, perturb_after(inputs, t, seed=i))
            np.testing.assert_array_equal(base[:t + 1], other[:t + 1], err_msg=render(node))
            checked += 1
            ops |= used(node, Call)
            variables |= used(node, Var)
        self.assertEqual(checked, 1000)
        # nowy operator albo zmienna w DSL-u automatycznie przechodzi przez ten test - albo test pada
        self.assertEqual(sorted(set(OPERATORS) - ops), [], "operators never exercised by the look-ahead test")
        self.assertEqual(sorted(set(VARIABLES) - variables), [], "variables never exercised by the look-ahead test")

    def test_value_does_not_depend_on_panel_start(self):
        rng = random.Random(99)
        inputs = make_inputs(T=260, N=5, seed=3)
        for _ in range(200):
            node = random_formula(rng, max_depth=4, windows=(1, 2, 3, 6, 12, 24))
            warmup = validate(node).warmup
            k = rng.randrange(1, 60)
            full = evaluate(node, inputs)
            late = evaluate(node, slice_from(inputs, k))
            np.testing.assert_array_equal(full[k + warmup:], late[warmup:], err_msg=render(node))

    def test_long_windows_are_causal_too(self):
        inputs = make_inputs(T=800, N=3, seed=5)
        for text in ("ema(close, 168)", "ts_decay_linear(returns, 336)", "ts_rank(volume, 720)",
                     "ts_corr(close, volume, 168)", "ts_argmax(high, 336)", "ts_skew(returns, 168)"):
            base = ev(text, inputs)
            other = ev(text, perturb_after(inputs, 700, seed=1))
            np.testing.assert_array_equal(base[:701], other[:701], err_msg=text)


class TestTimeSeriesOperators(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(7)
        self.x = rng.normal(0, 1, (60, 3))
        self.x[10, 1] = np.nan
        self.y = rng.normal(0, 1, (60, 3))
        self.ctx = ctx_all(self.x.shape)

    def reference(self, fn, d, *series):
        T, N = series[0].shape
        out = np.full((T, N), np.nan)
        for t in range(d - 1, T):
            for j in range(N):
                windows = [s[t - d + 1:t + 1, j] for s in series]
                if not any(np.isnan(w).any() for w in windows):
                    out[t, j] = fn(*windows)
        return out

    def check(self, op, fn, d, *series, decimal=10):
        got = OPERATORS[op].impl(self.ctx, *series, d)
        np.testing.assert_array_almost_equal(got, self.reference(fn, d, *series), decimal=decimal, err_msg=op)

    def test_rolling_statistics(self):
        d = 6
        self.check("ts_mean", np.mean, d, self.x)
        self.check("ts_sum", np.sum, d, self.x)
        self.check("ts_std", np.std, d, self.x)
        self.check("ts_min", np.min, d, self.x)
        self.check("ts_max", np.max, d, self.x)
        self.check("ts_zscore", lambda w: (w[-1] - w.mean()) / w.std(), d, self.x)
        self.check("ts_skew", lambda w: (((w - w.mean()) / w.std()) ** 3).mean(), d, self.x, decimal=8)

    def test_rank_and_argmax(self):
        d = 5
        self.check("ts_rank", lambda w: (w[:-1] < w[-1]).sum() / (d - 1), d, self.x)
        self.check("ts_argmax", lambda w: d - 1 - (len(w) - 1 - np.argmax(w[::-1])), d, self.x)
        self.check("ts_argmin", lambda w: d - 1 - (len(w) - 1 - np.argmin(w[::-1])), d, self.x)

    def test_argmax_tie_prefers_newest(self):
        x = np.array([[1.0], [3.0], [3.0], [2.0]])
        got = OPERATORS["ts_argmax"].impl(ctx_all(x.shape), x, 3)
        self.assertEqual(got[2, 0], 0.0)         # [1, 3, 3]: maksimum teraz
        self.assertEqual(got[3, 0], 1.0)         # [3, 3, 2]: nowsza z dwóch trójek, 1 świeca temu

    def test_pairs(self):
        d = 8
        self.check("ts_cov", lambda a, b: ((a - a.mean()) * (b - b.mean())).mean(), d, self.x, self.y)
        self.check("ts_corr", lambda a, b: np.corrcoef(a, b)[0, 1], d, self.x, self.y)

    def test_weighted(self):
        d = 4
        w = np.arange(1, d + 1, dtype=float)
        self.check("ts_decay_linear", lambda win: (win * w).sum() / w.sum(), d, self.x)
        alpha = 2 / (d + 1)
        n = 3 * d                                                       # EMA obcięta do 3d świec
        ew = (1 - alpha) ** np.arange(n - 1, -1, -1)
        got = OPERATORS["ema"].impl(self.ctx, self.x, d)
        ref = self.reference(lambda win: (win * ew).sum() / ew.sum(), n, self.x)
        np.testing.assert_array_almost_equal(got, ref, decimal=10)

    def test_delay_delta(self):
        got = OPERATORS["delay"].impl(self.ctx, self.x, 2)
        self.assertTrue(np.isnan(got[:2]).all())
        np.testing.assert_array_equal(got[2:], self.x[:-2])
        np.testing.assert_array_equal(OPERATORS["delta"].impl(self.ctx, self.x, 2)[5:], self.x[5:] - self.x[3:-2])

    def test_window_longer_than_history(self):
        got = OPERATORS["ts_mean"].impl(self.ctx, self.x[:3], 6)
        self.assertTrue(np.isnan(got).all())


class TestCrossSectionalOperators(unittest.TestCase):
    def test_rank_ties_nan_and_universe(self):
        x = np.array([[3.0, 1.0, 2.0, 2.0, np.nan, 9.0]])
        universe = np.array([[True, True, True, True, True, False]])
        got = OPERATORS["rank"].impl(EvalContext(universe), x)
        np.testing.assert_array_almost_equal(got[0, :4], [1.0, 0.0, 0.5, 0.5])
        self.assertTrue(np.isnan(got[0, 4]) and np.isnan(got[0, 5]))   # NaN i poza uniwersum

    def test_rank_single_asset(self):
        got = OPERATORS["rank"].impl(EvalContext(np.array([[True, False]])), np.array([[5.0, 1.0]]))
        self.assertEqual(got[0, 0], 0.5)

    def test_zscore_demean_scale_winsorize(self):
        x = np.array([[1.0, 2.0, 3.0, 100.0], [2.0, 2.0, 2.0, 2.0]])
        ctx = ctx_all(x.shape)
        z = OPERATORS["zscore"].impl(ctx, x)
        self.assertAlmostEqual(np.nanmean(z[0]), 0.0)
        self.assertTrue(np.isnan(z[1]).all())                           # zerowe odchylenie
        np.testing.assert_array_almost_equal(OPERATORS["demean"].impl(ctx, x)[1], [0, 0, 0, 0])
        self.assertAlmostEqual(np.abs(OPERATORS["scale"].impl(ctx, x)[0]).sum(), 1.0)
        w = OPERATORS["winsorize"].impl(ctx, x, 1.0)
        mean, std = x[0].mean(), x[0].std()
        self.assertAlmostEqual(w[0, 3], mean + std)

    def test_rank_chunking_matches_single_pass(self):
        rng = np.random.default_rng(1)
        x = rng.normal(size=(50, 4))
        ctx = ctx_all(x.shape)
        from src.quant.formula import operators
        full = operators.op_rank(ctx, x)
        old = operators.CS_CELLS
        operators.CS_CELLS = 16                                          # 1 wiersz na porcję
        try:
            np.testing.assert_array_equal(full, operators.op_rank(ctx, x))
        finally:
            operators.CS_CELLS = old


class TestElementwise(unittest.TestCase):
    def test_protected_operations(self):
        inputs = make_inputs(T=3, N=2, nan_rate=0)
        inputs.fields["close"][:] = [[0.0, -1.0], [2.0, 4.0], [1.0, 1.0]]
        inputs.universe[:] = True
        np.testing.assert_array_equal(np.isnan(ev("volume / close", inputs)[0]), [True, False])
        np.testing.assert_array_equal(np.isnan(ev("log(close)", inputs)[0]), [True, True])
        self.assertTrue(np.isnan(ev("sqrt(close)", inputs)[0, 1]))
        self.assertTrue(np.isnan(ev("pow(close, 0.5)", inputs)[0, 1]))
        self.assertEqual(ev("pow(close, 2)", inputs)[1, 1], 16.0)

    def test_comparisons_and_where(self):
        inputs = make_inputs(T=2, N=3, nan_rate=0)
        inputs.fields["close"][:] = [[1.0, 2.0, np.nan], [3.0, 1.0, 2.0]]
        inputs.universe[:] = True
        got = ev("close > 1.5", inputs)
        self.assertEqual(got[0, :2].tolist(), [0.0, 1.0])
        self.assertTrue(np.isnan(got[0, 2]))
        got = ev("where(close - 1.5, close, -close)", inputs)
        self.assertEqual(got[0, :2].tolist(), [-1.0, 2.0])
        self.assertTrue(np.isnan(got[0, 2]))
        np.testing.assert_array_equal(ev("clip(close, 1.5, 2.5)", inputs)[1], [2.5, 1.5, 2.0])


class TestEvaluate(unittest.TestCase):
    def test_result_masked_by_universe(self):
        inputs = make_inputs(nan_rate=0)
        got = ev("close", inputs)
        self.assertTrue(np.isnan(got[~inputs.universe]).all())
        np.testing.assert_array_equal(got[inputs.universe], inputs.fields["close"][inputs.universe])

    def test_derived_variables(self):
        inputs = make_inputs(nan_rate=0)
        inputs.universe[:] = True
        close = inputs.fields["close"]
        np.testing.assert_array_almost_equal(ev("returns", inputs)[1:], close[1:] / close[:-1] - 1)
        btc = ev("btc_returns", inputs)
        np.testing.assert_array_almost_equal(btc[5], np.full(close.shape[1], close[5, 0] / close[4, 0] - 1))
        ratio = ev("taker_buy_ratio", inputs)
        np.testing.assert_array_almost_equal(ratio, inputs.fields["taker_buy_quote_volume"] /
                                             inputs.fields["quote_volume"])

    def test_btc_returns_without_btc_column(self):
        inputs = make_inputs(symbols=[f"X{i}" for i in range(6)])
        self.assertTrue(np.isnan(ev("btc_returns", inputs)).all())

    def test_shared_cache(self):
        inputs = make_inputs()
        cache = {}
        a = evaluate(parse("rank(ts_std(returns, 24))"), inputs, cache)
        key = "ts_std(returns, 24)"
        self.assertIn(key, cache)
        sentinel = cache[key]
        b = evaluate(parse("zscore(ts_std(returns, 24))"), inputs, cache)
        self.assertIs(cache[key], sentinel)
        self.assertEqual(a.shape, b.shape)


class TestParser(unittest.TestCase):
    def test_precedence_and_unary(self):
        self.assertEqual(parse("close + volume * 2"),
                         Call("add", (Var("close"), Call("mul", (Var("volume"), Const(2.0))))))
        self.assertEqual(parse("-close"), Call("neg", (Var("close"),)))
        self.assertEqual(parse("-2"), Const(-2.0))
        self.assertEqual(parse("(close + volume) * 2").op, "mul")
        self.assertEqual(parse("close - volume - open"),
                         Call("sub", (Call("sub", (Var("close"), Var("volume"))), Var("open"))))
        self.assertEqual(parse("close + 1 > volume").op, "gt")
        self.assertEqual(parse("1.5e-3").value, 0.0015)

    def test_errors_have_positions(self):
        cases = {"close $ 2": 6, "ts_mean(close, 24": 17, "close volume": 6, "": 0, "rank()": None,
                 "Close": 0, "close +": 7}
        for text, pos in cases.items():
            with self.subTest(text=text):
                with self.assertRaises(FormulaError) as ctx:
                    compile_formula(text)
                self.assertEqual(ctx.exception.pos, pos)

    def test_too_long(self):
        with self.assertRaises(FormulaError):
            parse("close + " * 400 + "close")


class TestValidation(unittest.TestCase):
    def assert_invalid(self, text, fragment):
        with self.assertRaises(FormulaError) as ctx:
            compile_formula(text)
        self.assertIn(fragment, ctx.exception.message)

    def test_names_and_arity(self):
        self.assert_invalid("price", "unknown variable")
        self.assert_invalid("rank", "is an operator")
        self.assert_invalid("magic(close)", "unknown operator")
        self.assert_invalid("ts_mean(close)", "takes 2 argument")

    def test_windows_and_constants(self):
        self.assert_invalid("ts_mean(close, 25)", "window must be one of")
        self.assert_invalid("ts_mean(close, 1)", "window must be one of")
        self.assert_invalid("ts_mean(close, volume)", "window must be a number")
        compile_formula("delay(close, 1)")
        compile_formula("ema(close, 1)")
        self.assert_invalid("pow(close, 4)", "exponent")
        self.assert_invalid("clip(close, 2, 1)", "lo must be lower")
        self.assert_invalid("winsorize(close, 50)", "(0, 10]")
        self.assert_invalid("rank(2)", "not a number")
        self.assert_invalid("2 + 3", "constant expression")
        self.assert_invalid("ts_mean(close, 24) * 0 + 1 + 2 + 3", "too many numeric constants")

    def test_limits(self):
        deep = "close"
        for _ in range(8):
            deep = f"abs({deep})"
        self.assert_invalid(deep, "too deep")
        wide = " + ".join(["close"] * 16)
        self.assert_invalid(wide, "too complex")

    def test_complexity_and_warmup(self):
        cases = {"ts_mean(returns, 24)": 24, "delay(close, 48)": 48, "ema(close, 12)": 35,
                 "ts_corr(close, volume, 24)": 23, "rank(close)": 0,
                 "ts_mean(delta(close, 24), 168)": 24 + 167}
        for text, warmup in cases.items():
            self.assertEqual(compile_formula(text).complexity.warmup, warmup, text)
        c = compile_formula("rank(ts_mean(returns, 24) / ts_std(returns, 168)) - rank(funding)").complexity
        self.assertEqual((c.nodes, c.depth, c.constants), (11, 5, 0))


class TestCanonical(unittest.TestCase):
    def test_commutative_and_associative(self):
        same = ["rank(close) + rank(volume) + funding", "funding + (rank(volume) + rank(close))",
                "rank(volume) + funding + rank(close)"]
        self.assertEqual(len({fingerprint(parse(t)) for t in same}), 1)
        self.assertEqual(fingerprint(parse("min(close, open)")), fingerprint(parse("min(open, close)")))
        self.assertNotEqual(fingerprint(parse("close - open")), fingerprint(parse("open - close")))
        self.assertEqual(fingerprint(parse("close * 0.30000000000000004")), fingerprint(parse("close * 0.3")))

    def test_render_round_trip(self):
        rng = random.Random(5)
        for _ in range(300):
            node = random_formula(rng)
            self.assertEqual(parse(render(node)), node)
            canonical = canonicalize(node)
            self.assertEqual(canonicalize(parse(render(canonical))), canonical)
            self.assertEqual(validate(canonical).warmup, validate(node).warmup)

    def test_compiled_dict(self):
        body = compile_formula("rank(funding) * -1").as_dict()
        self.assertEqual(body["canonical"], "((-1) * rank(funding))")
        self.assertEqual(len(body["fingerprint"]), 64)
        self.assertEqual(body["warmup_hours"], 0)


class TestSpec(unittest.TestCase):
    def test_spec_lists_everything_from_the_registry(self):
        spec = dsl_spec()
        self.assertEqual({o["name"] for o in spec["operators"]}, set(OPERATORS))
        self.assertIn(720, spec["windows"])
        self.assertEqual(spec["limits"]["max_nodes"], LIMITS.max_nodes)
        self.assertIn("returns", {v["name"] for v in spec["variables"]})

    def test_every_operator_is_exercised_by_random_generation(self):
        rng = random.Random(0)
        seen = set()
        for _ in range(2000):
            stack = [random_formula(rng)]
            while stack:
                n = stack.pop()
                if isinstance(n, Call):
                    seen.add(n.op)
                    stack.extend(n.args)
        self.assertEqual(seen, set(OPERATORS))


if __name__ == "__main__":
    unittest.main()
