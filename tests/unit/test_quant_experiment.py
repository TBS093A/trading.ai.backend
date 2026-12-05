"""Ręczny eksperyment z własnymi wzorami (src/quant/experiment.py) - na atrapie archiwów, bez sieci."""

import csv
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from src.quant.experiment import experiment_report, markdown, parse_formulas, parse_month, write_series
from src.quant.market_data import MarketDataSettings
from src.quant.market_data.adapters.data_vision import DataVisionHistory
from src.quant.research import ENGINE_VERSION, ResearchSettings, Thresholds
from tests.unit.test_quant_data_vision import DAY_MS, FakeArchive, market

MOMENTUM = "rank(ts_sum(returns, 168))"


class TestParsing(unittest.TestCase):
    def test_formulas_one_per_line_with_optional_name(self):
        text = f"# comment\n{MOMENTUM}\n\nreversal: -rank(ts_sum(returns, 24))\n"
        self.assertEqual(parse_formulas([text, "rank(volume)"]),
                         [(MOMENTUM, MOMENTUM), ("reversal", "-rank(ts_sum(returns, 24))"),
                          ("rank(volume)", "rank(volume)")])
        self.assertEqual(parse_formulas(["rank(volume); a: rank(trades)"]),
                         [("rank(volume)", "rank(volume)"), ("a", "rank(trades)")])

    def test_month(self):
        self.assertEqual(parse_month("2021-03"), 1614556800000)
        with self.assertRaises(ValueError):
            parse_month("03/2021")


class TestExperiment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel = market(15 * 31, 12, seed=5)                    # 2020-01-01 - 2021-04-09
        cls.now = int(cls.panel.times[-1]) + 3 * DAY_MS              # ostatni opublikowany miesiąc: 2021-03
        cls.settings = ResearchSettings(thresholds=replace(Thresholds(), min_periods=60), neutralize=(),
                                        fee=0.001, slippage=0.0003)
        cls.market = MarketDataSettings(universe_size=10)

    def run_experiment(self, formulas, **kw):
        archive = FakeArchive(self.panel)
        report, series = experiment_report(DataVisionHistory(archive), self.now, formulas, symbols=self.panel.symbols,
                                           settings=self.settings, market=self.market, **kw)
        return archive, report, series

    def test_formulas_share_data_and_costs_and_skip_holdout(self):
        formulas = parse_formulas([f"{MOMENTUM}\nreversal: -rank(ts_sum(returns, 24))"])
        archive, report, series = self.run_experiment(formulas, months=13)
        self.assertEqual(report["engine_version"], ENGINE_VERSION)
        self.assertEqual((report["settings"]["fee"], report["settings"]["slippage"]), (0.001, 0.0003))
        self.assertEqual(report["periods"]["holdout_hidden_from"], "2021-01-01")
        loaded = {m for k, s, m in archive.requests if not (k == "klines" and s == "BTCUSDT" and m == "2021-03")}
        self.assertEqual(max(loaded), "2020-12")                         # HOLDOUT niepobierany

        rows = report["results"]
        self.assertEqual([r["name"] for r in rows], [MOMENTUM, "reversal"])
        self.assertTrue(all(r["fingerprint"] and r["generator"] == "formula" for r in rows))
        for r in rows:
            self.assertNotIn("holdout", r)
            for period in ("dev", "validation"):
                self.assertIn("sharpe_net", r[period])
                self.assertIn("annual_return", r[period])
        # te same rebalanse (dane, okna) dla obu wzorów; DEV startuje po rozgrzewce wzoru (168 h vs 24 h)
        by_name = {}
        for s in series:
            by_name.setdefault(s["name"], []).append((s["period"], s["time"]))
        mom, rev = by_name[MOMENTUM], by_name["reversal"]
        self.assertEqual([x for x in mom if x[0] == "validation"], [x for x in rev if x[0] == "validation"])
        self.assertEqual(rev[-len(mom):], mom)
        self.assertEqual(len(rev) - len(mom), 6)
        self.assertEqual({p for p, _ in by_name[MOMENTUM]}, {"dev", "validation"})
        self.assertTrue(all(t < "2021-01-01" for _, t in by_name[MOMENTUM]))
        n_dev = sum(1 for p, _ in by_name[MOMENTUM] if p == "dev")
        self.assertEqual(n_dev, rows[0]["dev"]["n_periods"])

        equity = {}
        for s in series:
            self.assertAlmostEqual(s["net"], s["gross"] + s["funding"] - s["cost"], places=12)
            key = (s["name"], s["period"])
            equity[key] = equity.get(key, 1.0) * (1.0 + s["net"])
            self.assertAlmostEqual(s["equity"], equity[key], places=9)

        md = markdown(report)
        self.assertIn(f"`{MOMENTUM}`", md)
        self.assertIn("reversal (`-rank(ts_sum(returns, 24))`)", md)
        self.assertIn("HOLDOUT from 2021-01-01 is not loaded", md)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "series.csv"
            write_series(path, series)
            with path.open(encoding="utf-8") as f:
                self.assertEqual(len(list(csv.DictReader(f))), len(series))

    def test_deflated_sharpe_does_not_depend_on_order(self):
        """#35: ta sama paczka w odwrotnej kolejności - ten sam DSR i N per fingerprint; powtórzony wzór
        nie zwiększa N. PnL i werdykty bez zmian."""
        batch = [(MOMENTUM, MOMENTUM), ("reversal", "-rank(ts_sum(returns, 24))"), ("volume", "rank(volume)")]
        _, forward, _ = self.run_experiment(batch, months=13)
        _, backward, _ = self.run_experiment(batch[::-1] + [batch[0]], months=13)     # odwrotnie + powtórka
        self.assertEqual(forward["deflated_sharpe"]["n_trials"], 3)
        self.assertEqual(backward["deflated_sharpe"]["n_trials"], 3)
        by_fp = lambda rep: {r["fingerprint"]: r for r in rep["results"]}   # noqa: E731
        f, b = by_fp(forward), by_fp(backward)
        self.assertEqual(set(f), set(b))
        for fp, row in f.items():
            self.assertEqual(row["dev"]["n_trials"], 3)
            self.assertEqual(b[fp]["dev"]["n_trials"], 3)
            self.assertAlmostEqual(row["dev"]["deflated_sharpe"], b[fp]["dev"]["deflated_sharpe"], places=12)
            self.assertEqual(row["dev"]["sharpe_net"], b[fp]["dev"]["sharpe_net"])
            self.assertEqual((row["outcome"], row["stage"]), (b[fp]["outcome"], b[fp]["stage"]))
        repeated = [r for r in backward["results"] if r["formula"] == MOMENTUM]
        self.assertEqual(len(repeated), 2)
        self.assertEqual(repeated[0]["dev"], repeated[1]["dev"])

    def test_end_month_and_baselines(self):
        _, report, _ = self.run_experiment([(MOMENTUM, MOMENTUM)], months=12, end_month=parse_month("2021-02"),
                                           baselines=True)
        self.assertEqual((report["data"]["first_month"], report["data"]["last_month"]), ("2020-03", "2021-02"))
        self.assertEqual(report["settings"]["end_month"], "2021-02")
        generators = [r["generator"] for r in report["results"]]
        self.assertEqual(generators, ["formula"] + ["baseline"] * 17)
        self.assertIn("(baseline)", markdown(report))

    def test_unpublished_month_and_empty_input_are_rejected(self):
        with self.assertRaises(ValueError):
            self.run_experiment([(MOMENTUM, MOMENTUM)], end_month=parse_month("2021-04"))
        with self.assertRaises(ValueError):
            self.run_experiment([])


if __name__ == "__main__":
    unittest.main()
