"""
Przegląd nocnych raportów quant przez LLM -> issue w repozytorium (workflow quant-nightly.yml, job review).

Wejście: report.json kalibracji sita i raportu research (bez list źródeł). Wyjście: treść issue (Markdown)
z werdyktem, obserwacjami z dowodami w liczbach i proponowanymi zmianami / eksperymentami - zespół je
przegląda i na ich podstawie stroi silnik. Zamknięty poprzedni przegląd (treść + komentarze) idzie do
promptu, żeby model wiedział, co już zrobiono albo odrzucono.

Odcisk (fingerprint) = wersja silnika + ostatni miesiąc danych + wyniki (zaokrąglone) + kalibracja.
Workflow nie woła LLM-a, gdy jest otwarty przegląd albo ostatni przegląd ma ten sam odcisk (archiwa są
miesięczne - większość nocy daje identyczne wyniki).

    python -m src.quant.review fingerprint --calibration quant-calibration --research quant-research
    python -m src.quant.review issue --calibration ... --research ... --previous prev.md --out issue.md
"""

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from .generator.settings import PRICES

MODEL = "claude-opus-5-5"
MAX_TOKENS = 16_000
MARKER = "quant-review fingerprint="
LABEL = "quant-review"

SYSTEM = """You review the nightly reports of a cross-sectional quant engine for Binance USDT-M perpetuals.
Formulas (a DSL over hourly candles) are scored daily, turned into dollar- and beta-neutral weights and
pushed through a sieve: sanity (coverage, turnover, periods) -> DEV gate (rank IC, ICIR, Sharpe) ->
VALIDATION gate (Sharpe, same IC sign). HOLDOUT is hidden from these reports on purpose - never ask for it.
The calibration report measures the sieve on synthetic markets: false positives on pure noise and recall on
a planted signal of known IC.

Your reader is the engineer tuning the engine. Be concrete and skeptical:
- every observation cites numbers from the reports (formula name, period, metric);
- separate what the data shows from what you suspect; flag multiple-testing luck (deflated Sharpe,
  number of trials) and regime dependence (DEV vs VALIDATION disagreement);
- proposals must be actionable in this engine: threshold changes (with the calibration trade-off),
  cost/turnover handling, neutralization factors, new hand-written baselines (valid DSL), universe;
- if nothing deserves action, say so - an empty proposal list is a valid answer.
Write in Polish."""

SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "verdict", "summary", "findings", "proposals"],
    "properties": {
        "title": {"type": "string", "description": "issue title, max ~80 chars, no date"},
        "verdict": {"type": "string", "enum": ["ok", "attention", "problem"]},
        "summary": {"type": "string", "description": "3-5 sentences"},
        "findings": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["area", "observation", "evidence"],
            "properties": {"area": {"type": "string", "enum": ["calibration", "baselines", "random", "costs",
                                                                "universe", "data", "other"]},
                           "observation": {"type": "string"}, "evidence": {"type": "string"}}}},
        "proposals": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["change", "why", "how_to_verify", "priority"],
            "properties": {"change": {"type": "string"}, "why": {"type": "string"},
                           "how_to_verify": {"type": "string"},
                           "priority": {"type": "string", "enum": ["high", "medium", "low"]}}}},
    },
}
VERDICT = {"ok": "🟢 ok", "attention": "🟡 do sprawdzenia", "problem": "🔴 problem"}


def load(directory: Path) -> Optional[Dict[str, Any]]:
    path = Path(directory) / "report.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def _round(x: Any) -> Any:
    if isinstance(x, float):
        return round(x, 4)
    if isinstance(x, dict):
        return {k: _round(v) for k, v in sorted(x.items())}
    if isinstance(x, list):
        return [_round(v) for v in x]
    return x


def compact(calibration: Optional[Dict[str, Any]], research: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Raporty bez list źródeł (sumy SHA-256 archiwów) - to, co widzi model i co wchodzi do odcisku."""
    out: Dict[str, Any] = {}
    if calibration:
        out["calibration"] = {k: calibration[k] for k in ("engine_version", "settings", "noise", "planted",
                                                          "control_validated", "failures") if k in calibration}
    if research:
        r = dict(research)
        r["data"] = {k: v for k, v in r.get("data", {}).items() if k not in ("sources", "downloaded")}
        r.pop("generated_at", None)
        out["research"] = r
    return _round(out)


def fingerprint(calibration: Optional[Dict[str, Any]], research: Optional[Dict[str, Any]]) -> str:
    payload = json.dumps(compact(calibration, research), sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def prompt(calibration, research, previous: Optional[str]) -> str:
    parts = ["Nightly reports (JSON):", json.dumps(compact(calibration, research), indent=1, default=str)]
    if previous:
        parts += ["", "The previous review (closed by the team; its comments say what was done or rejected):",
                  previous[:20_000]]
    if calibration is None or research is None:
        parts += ["", "Note: one of the reports is missing (its job failed) - mention it."]
    return "\n".join(parts)


def render(data: Dict[str, Any], fp: str, model: str, input_tokens: int, output_tokens: int,
           run_url: Optional[str]) -> str:
    lines = [f"**Werdykt:** {VERDICT.get(data['verdict'], data['verdict'])}", "", data["summary"], ""]
    if data["findings"]:
        lines += ["## Obserwacje", ""]
        lines += [f"- **{f['area']}** - {f['observation']}  \n  _{f['evidence']}_" for f in data["findings"]]
        lines.append("")
    lines += ["## Propozycje", ""]
    if data["proposals"]:
        order = {"high": 0, "medium": 1, "low": 2}
        for p in sorted(data["proposals"], key=lambda p: order.get(p["priority"], 3)):
            lines += [f"- [ ] **[{p['priority']}]** {p['change']}  \n  Dlaczego: {p['why']}  \n"
                      f"  Jak sprawdzić: {p['how_to_verify']}"]
    else:
        lines.append("Brak - nic nie wymaga zmian.")
    price = PRICES.get(model)
    cost = f", ~${(input_tokens * price[0] + output_tokens * price[1]) / 1e6:.2f}" if price else ""
    lines += ["", "---", f"Raporty: {run_url or 'artefakty przebiegu quant-nightly'}. "
              f"Model `{model}`, {input_tokens} / {output_tokens} tokenów{cost}. "
              "Zamknij issue (z komentarzem, co zrobiono / odrzucono), żeby następna noc mogła dodać kolejny przegląd.",
              f"<!-- {MARKER}{fp} -->"]
    return "\n".join(lines) + "\n"


async def review(llm: Any, calibration, research, previous: Optional[str], run_url: Optional[str]) -> Dict[str, str]:
    result = await llm.complete_structured(SYSTEM, prompt(calibration, research, previous), SCHEMA,
                                           "quant_review", MODEL, MAX_TOKENS, effort="high")
    if result.error or not result.data:
        raise RuntimeError(f"LLM review failed: {result.error}")
    fp = fingerprint(calibration, research)
    body = render(result.data, fp, result.model, result.input_tokens, result.output_tokens, run_url)
    return {"title": result.data["title"], "body": body, "fingerprint": fp}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LLM review of the nightly quant reports")
    parser.add_argument("command", choices=("fingerprint", "issue"))
    parser.add_argument("--calibration", type=Path, default=Path("quant-calibration"))
    parser.add_argument("--research", type=Path, default=Path("quant-research"))
    parser.add_argument("--previous", type=Path, help="Markdown of the last closed review with its comments")
    parser.add_argument("--run-url")
    parser.add_argument("--out", type=Path, default=Path("quant-review"))
    args = parser.parse_args(argv)
    calibration, research = load(args.calibration), load(args.research)
    if calibration is None and research is None:
        print("no reports to review", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    if args.command == "fingerprint":
        fp = fingerprint(calibration, research)
        (args.out / "fingerprint.txt").write_text(fp + "\n", encoding="utf-8")
        print(fp)
        return 0
    from ..api.api_fabric import ApiFabric                 # composition: klient Anthropic z src/api
    previous = args.previous.read_text(encoding="utf-8") if args.previous and args.previous.is_file() else None
    out = asyncio.run(review(ApiFabric().get_anthropic_api(), calibration, research, previous, args.run_url))
    (args.out / "title.txt").write_text(out["title"].strip() + "\n", encoding="utf-8")
    (args.out / "body.md").write_text(out["body"], encoding="utf-8")
    print(out["body"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
