"""Kalibracja sita (research/calibration.py) i sito offline (research/offline.py) na krótkich rynkach
syntetycznych - pełna kalibracja (420 dni, 4 panele) chodzi w nocnym workflow quant-nightly.yml."""

import unittest
from dataclasses import replace

import numpy as np

from src.quant.formula import compile_formula, evaluate
from src.quant.research import ResearchSettings, Thresholds
from src.quant.research.backtest import HOUR_MS
from src.quant.research.calibration import (CONTROL, PLANTED, CalibrationSettings, MarketSpec, calibrate,
                                            markdown, synthetic_market)
from src.quant.research.offline import NotEnoughHistory, evaluate_all, offline_context, stage_counts, until

DAY_MS = 24 * HOUR_MS
SHORT = ResearchSettings(validation_days=40, holdout_days=20,
                         thresholds=replace(Thresholds(), min_periods=60))
MARKET = MarketSpec(days=170, assets=20)


class TestSyntheticMarket(unittest.TestCase):
    def test_shape_prices_and_funding(self):
        p = synthetic_market(MARKET, seed=1)
        self.assertEqual(p.shape, (170 * 24, 20))
        self.assertEqual(p.symbols[0], "BTCUSDT")
        np.testing.assert_allclose(p.fields["open"][1:], p.fields["close"][:-1])
        self.assertTrue((p.fields["high"] >= p.fields["close"]).all() and (p.fields["low"] <= p.fields["open"]).all())
        settle = np.flatnonzero((p.times + HOUR_MS) % (8 * HOUR_MS) == 0)
        self.assertTrue(np.isnan(p.fields["funding"][:settle[0]]).all())
        self.assertFalse(np.isnan(p.fields["funding"][settle[0]:]).any())
        # stawka stała między rozliczeniami
        np.testing.assert_array_equal(p.fields["funding"][settle[0]], p.fields["funding"][settle[1] - 1])

    def test_planted_signal_has_the_requested_ic(self):
        p = synthetic_market(replace(MARKET, planted_ic=0.1, assets=40), seed=3)
        score = evaluate(compile_formula(PLANTED).node, p)
        rows = np.arange(23, len(p.times) - 25, 24)                     # świeca 23:00 -> następne 24h
        fwd = p.fields["open"][rows + 25] / p.fields["open"][rows + 1] - 1
        ics = [np.corrcoef(score[r], f - f.mean())[0, 1] for r, f in zip(rows, fwd)]
        self.assertAlmostEqual(float(np.mean(ics)), 0.1, delta=0.035)
        noise = synthetic_market(replace(MARKET, assets=40), seed=3)
        fwd0 = noise.fields["open"][rows + 25] / noise.fields["open"][rows + 1] - 1
        ics0 = [np.corrcoef(score[r], f)[0, 1] for r, f in zip(rows, fwd0)]
        self.assertLess(abs(float(np.mean(ics0))), 0.03)

    def test_same_seed_same_market(self):
        a, b = synthetic_market(MARKET, 9), synthetic_market(MARKET, 9)
        for k in a.fields:
            np.testing.assert_array_equal(a.fields[k], b.fields[k])


class TestOfflineSieve(unittest.TestCase):
    def test_context_hides_holdout(self):
        p = synthetic_market(MARKET, seed=2)
        ctx = offline_context(p, SHORT)
        self.assertLess(ctx.inputs.times[-1], ctx.periods.holdout.start)
        self.assertEqual(ctx.inputs.times[-1], ctx.periods.holdout.start - HOUR_MS)
        self.assertEqual(until(p, int(p.times[10])).shape, (11, 20))
        with self.assertRaises(NotEnoughHistory):
            offline_context(until(p, int(p.times[24 * 50])), SHORT)

    def test_planted_signal_passes_and_control_fails(self):
        p = synthetic_market(replace(MARKET, planted_ic=0.1), seed=4)
        ctx = offline_context(p, SHORT, as_of=int(p.times[-1]) + HOUR_MS + SHORT.holdout_days * DAY_MS)
        hit, control, junk = evaluate_all([("planted", PLANTED), ("control", CONTROL), ("bad", "rank(")], ctx)
        self.assertEqual(hit.verdict.outcome, "validated", hit.verdict)
        self.assertEqual(control.verdict.stage, "dev")
        self.assertEqual(junk.verdict.stage, "parse")
        counts = stage_counts([hit, control, junk])
        self.assertEqual((counts["validated"], counts["dev"], counts["parse"]), (1, 1, 1))


class TestCalibration(unittest.TestCase):
    def test_report_and_gates(self):
        settings = CalibrationSettings(panels=1, random_formulas=3, planted_ics=(0.1,), recall_ic=0.1,
                                       market=MARKET)
        report = calibrate(settings, SHORT)
        self.assertEqual(report.noise["candidates"], 17 + 3)
        self.assertEqual(report.control_validated, 0)
        self.assertEqual(report.settings["recall"], {"0.1": 1.0})
        self.assertLessEqual(report.noise["false_positive_rate"], settings.max_false_positive_rate)
        self.assertEqual(report.failures, [])
        self.assertIn("All calibration checks passed", markdown(report))
        strict = calibrate(replace(settings, baselines=False, random_formulas=0, planted_ics=(0.005,),
                                   recall_ic=0.005), SHORT)
        self.assertTrue(any(f.startswith("recall at IC 0.005") for f in strict.failures))


if __name__ == "__main__":
    unittest.main()
