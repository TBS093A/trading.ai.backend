"""Przegląd nocnych raportów przez LLM (src/quant/review.py): odcisk raportów, prompt, treść issue -
na atrapie klienta, bez sieci."""

import asyncio
import copy
import tempfile
import unittest
from pathlib import Path

from src.api.llms.structured import StructuredCompletion
from src.quant.review import MARKER, SCHEMA, fingerprint, main, prompt, render, review

CALIBRATION = {"engine_version": 4, "settings": {"recall": {"0.06": 1.0}},
               "noise": {"candidates": 228, "validated": 0, "false_positive_rate": 0.0},
               "planted": [], "control_validated": 0, "failures": []}
RESEARCH = {"engine_version": 4, "generated_at": "2026-12-04",
            "data": {"last_month": "2026-11", "archives": 1230, "downloaded": 1231,
                     "sources": [{"url": "u", "sha256": "s"}]},
            "results": [{"name": "near 30d high", "outcome": "validated",
                         "dev": {"sharpe_net": 1.414213562}}]}
ANSWER = {"title": "Jeden baseline przechodzi sito", "verdict": "attention", "summary": "Krótko.",
          "findings": [{"area": "baselines", "observation": "near 30d high", "evidence": "DSR 0.13"}],
          "proposals": [{"change": "low", "why": "w", "how_to_verify": "h", "priority": "low"},
                        {"change": "high one", "why": "w", "how_to_verify": "h", "priority": "high"}]}


class FakeLLM:
    def __init__(self, data=ANSWER, error=None):
        self.data, self.error, self.calls = data, error, []

    async def complete_structured(self, system, prompt, schema, name, model, max_tokens, effort="medium"):
        self.calls.append({"system": system, "prompt": prompt, "schema": schema, "model": model, "effort": effort})
        return StructuredCompletion(self.data, model, 12_000, 3_000, self.error)


class TestFingerprint(unittest.TestCase):
    def test_ignores_run_noise_but_not_results(self):
        fp = fingerprint(CALIBRATION, RESEARCH)
        noisy = copy.deepcopy(RESEARCH)
        noisy["generated_at"] = "2026-12-05"
        noisy["data"]["downloaded"] = 0
        noisy["data"]["sources"] = []
        noisy["results"][0]["dev"]["sharpe_net"] = 1.41421999          # poniżej zaokrąglenia
        self.assertEqual(fingerprint(CALIBRATION, noisy), fp)
        changed = copy.deepcopy(RESEARCH)
        changed["results"][0]["outcome"] = "rejected"
        self.assertNotEqual(fingerprint(CALIBRATION, changed), fp)
        self.assertNotEqual(fingerprint(None, RESEARCH), fp)

    def test_prompt_has_no_sources_and_carries_previous_review(self):
        text = prompt(CALIBRATION, RESEARCH, "poprzedni przegląd: odrzucone X")
        self.assertNotIn("sha256", text)
        self.assertIn("odrzucone X", text)
        self.assertIn("missing", prompt(None, RESEARCH, None))


class TestReview(unittest.TestCase):
    def test_issue_body(self):
        llm = FakeLLM()
        out = asyncio.run(review(llm, CALIBRATION, RESEARCH, None, "https://run"))
        self.assertEqual(out["title"], ANSWER["title"])
        self.assertEqual(llm.calls[0]["schema"], SCHEMA)
        self.assertEqual(llm.calls[0]["effort"], "high")
        body = out["body"]
        self.assertIn(f"<!-- {MARKER}{out['fingerprint']} -->", body)
        self.assertLess(body.index("high one"), body.index("**[low]**"))      # priorytety od najwyższego
        self.assertIn("🟡", body)
        self.assertIn("https://run", body)
        self.assertIn("~$0.11", body)                                         # 12k * $4 + 3k * $20 / 1M

    def test_failed_call_raises(self):
        with self.assertRaises(RuntimeError):
            asyncio.run(review(FakeLLM(None, "model refused"), CALIBRATION, RESEARCH, None, None))

    def test_empty_proposals(self):
        body = render({**ANSWER, "proposals": [], "findings": []}, "abc", "unknown-model", 1, 1, None)
        self.assertIn("Brak - nic nie wymaga zmian.", body)
        self.assertNotIn("~$", body)

    def test_cli_fingerprint(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "cal").mkdir()
            (root / "cal" / "report.json").write_text(json.dumps(CALIBRATION))
            rc = main(["fingerprint", "--calibration", str(root / "cal"), "--research", str(root / "none"),
                       "--out", str(root / "out")])
            self.assertEqual(rc, 0)
            self.assertEqual((root / "out" / "fingerprint.txt").read_text().strip(), fingerprint(CALIBRATION, None))
            self.assertEqual(main(["fingerprint", "--calibration", str(root / "x"), "--research", str(root / "y"),
                                   "--out", str(root / "out")]), 1)


if __name__ == "__main__":
    unittest.main()
