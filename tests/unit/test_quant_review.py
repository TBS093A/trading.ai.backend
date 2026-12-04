"""Przegląd nocnych raportów przez LLM (src/quant/review.py): odcisk raportów, prompt, treść issue -
na atrapie klienta, bez sieci."""

import asyncio
import copy
import tempfile
import unittest
from pathlib import Path

import anthropic

from src.api.llms.structured import StructuredCompletion
from src.quant.review import (MARKER, SCHEMA, LLMUnavailable, fingerprint, main, parse_state, prompt, render,
                              review, sync)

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
    def __init__(self, data=ANSWER, error=None, raises=None):
        self.data, self.error, self.raises, self.calls = data, error, raises, []

    async def complete_structured(self, system, prompt, schema, name, model, max_tokens, effort="medium"):
        self.calls.append({"system": system, "prompt": prompt, "schema": schema, "model": model, "effort": effort})
        if self.raises:
            raise self.raises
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

    def test_failed_call_is_unavailable(self):
        with self.assertRaises(LLMUnavailable):
            asyncio.run(review(FakeLLM(None, "model refused"), CALIBRATION, RESEARCH, None, None))
        with self.assertRaises(LLMUnavailable):                    # SDK errors: billing, overload, auth, network
            asyncio.run(review(FakeLLM(raises=anthropic.AnthropicError("credit balance is too low")),
                               CALIBRATION, RESEARCH, None, None))
        with self.assertRaises(ValueError):                        # a bug in this code is not "unavailable"
            asyncio.run(review(FakeLLM(raises=ValueError("bug")), CALIBRATION, RESEARCH, None, None))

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


REPORTS = {"Raport kalibracji sita": "# kalibracja\nFP 0%", "Raport research (prawdziwe dane)": "# research"}
BILLING = anthropic.AnthropicError("400 Your credit balance is too low")


def run_sync(llm=None, open_body=None, previous=None, force=False, research=RESEARCH, today="2026-12-05"):
    factory = (lambda: llm) if llm is not None else None
    return asyncio.run(sync(CALIBRATION, research, REPORTS, open_body, previous, "https://run", factory,
                            force=force, today=today))


class TestSync(unittest.TestCase):
    def test_new_issue_with_review(self):
        out = run_sync(FakeLLM())
        self.assertEqual((out["action"], out["status"], out["title"]), ("create", "ok", ANSWER["title"]))
        self.assertEqual(parse_state(out["body"]), {"latest": fingerprint(CALIBRATION, RESEARCH), "seen": 1,
                                                    "last": "2026-12-05", "llm": "done"})

    def test_new_issue_with_reports_when_llm_unavailable_or_unconfigured(self):
        for out in (run_sync(FakeLLM(raises=BILLING)), run_sync(None)):
            self.assertEqual((out["action"], out["status"]), ("create", "pending"))
            self.assertEqual(parse_state(out["body"])["llm"], "pending")
            body = out["body"]
            self.assertIn("⚪ niedostępny", body)
            self.assertIn("near 30d high", body)                     # key numbers pulled out of report.json
            self.assertIn("fałszywe alarmy na szumie 0.0% (0/228)", body)
            self.assertIn("<summary>Raport kalibracji sita</summary>", body)
            self.assertIn("1 wzór(y) przeszło", out["title"])
        self.assertIn("credit balance", run_sync(FakeLLM(raises=BILLING))["reason"])
        self.assertIn("poświadczeń", run_sync(None)["reason"])

    def test_open_issue_same_reports_only_bumps(self):
        body = run_sync(None)["body"]
        out = run_sync(None, open_body=body, today="2026-12-06")
        self.assertEqual((out["action"], out["comment"]), ("bump", None))
        state = parse_state(out["body"])
        self.assertEqual((state["seen"], state["last"]), (2, "2026-12-06"))
        self.assertIn("potwierdzone w 2 nocnych przebiegach", out["body"])
        self.assertEqual(out["body"].count("quant-review state="), 1)    # footer replaced, not appended
        self.assertEqual(parse_state(run_sync(None, open_body=out["body"])["body"])["seen"], 3)

    def test_open_issue_changed_reports_go_in_as_comment(self):
        body = run_sync(FakeLLM())["body"]
        changed = copy.deepcopy(RESEARCH)
        changed["results"][0]["outcome"] = "rejected"
        llm = FakeLLM()
        out = run_sync(llm, open_body=body, research=changed)
        self.assertEqual(out["action"], "comment")
        self.assertTrue(out["comment"].startswith("## Nowe raporty"))
        self.assertIn("żaden wzór nie przeszedł", out["comment"])
        self.assertEqual(llm.calls, [])                              # no LLM while the team has an open review
        self.assertEqual(parse_state(out["body"])["latest"], fingerprint(CALIBRATION, changed))

    def test_pending_issue_gets_the_review_once_the_llm_answers(self):
        pending = run_sync(None)["body"]
        out = run_sync(FakeLLM(), open_body=pending)
        self.assertEqual((out["action"], out["status"], out["title"]), ("comment", "ok", ANSWER["title"]))
        self.assertTrue(out["comment"].startswith("## Przegląd LLM"))
        self.assertEqual(parse_state(out["body"])["llm"], "done")
        self.assertNotIn("⚪ niedostępny", out["body"])                # header says the review is there
        self.assertIn("🟢 dostępny w komentarzu", out["body"])
        self.assertIn("<summary>Raport kalibracji sita</summary>", out["body"])   # reports stay
        still = run_sync(FakeLLM(raises=BILLING), open_body=pending)  # still unavailable, same reports
        self.assertEqual(still["action"], "bump")

    def test_closed_review_with_same_reports_is_skipped_unless_forced(self):
        closed = run_sync(FakeLLM())["body"]
        self.assertEqual(run_sync(FakeLLM(), previous=closed)["action"], "skip")
        self.assertEqual(run_sync(FakeLLM(), previous=closed, force=True)["action"], "create")
        legacy = f"old review\n<!-- {MARKER}{fingerprint(CALIBRATION, RESEARCH)} -->"   # before the state footer
        self.assertEqual(run_sync(FakeLLM(), previous=legacy)["action"], "skip")

    def test_closed_pending_issue_gets_its_review_without_duplicates(self):
        closed_pending = run_sync(None)["body"]                      # closed before the LLM came back
        out = run_sync(FakeLLM(), previous=closed_pending)
        self.assertEqual((out["action"], out["status"], out["title"]), ("create", "ok", ANSWER["title"]))
        again = run_sync(FakeLLM(raises=BILLING), previous=closed_pending)   # still unavailable
        self.assertEqual(again["action"], "skip")                    # no copy of the closed issue
        self.assertIn("credit balance", again["reason"])
        self.assertEqual(run_sync(None, previous=closed_pending)["action"], "skip")

    def test_cli_sync_writes_action_files(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name, data in (("cal", CALIBRATION), ("res", RESEARCH)):
                (root / name).mkdir()
                (root / name / "report.json").write_text(json.dumps(data))
            (root / "res" / "report.md").write_text("# research md")
            rc = main(["sync", "--calibration", str(root / "cal"), "--research", str(root / "res"),
                       "--out", str(root / "out"), "--run-url", "https://run"])
            self.assertEqual(rc, 0)
            out = root / "out"
            self.assertEqual((out / "action.txt").read_text().strip(), "create")
            self.assertEqual((out / "status.txt").read_text().strip(), "pending")
            self.assertIn("# research md", (out / "body.md").read_text())
            self.assertFalse((out / "comment.md").exists())


if __name__ == "__main__":
    unittest.main()
