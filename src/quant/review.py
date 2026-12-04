"""
Przegląd nocnych raportów quant przez LLM -> issue w repozytorium (workflow quant-nightly.yml, job review).

Wejście: report.json kalibracji sita i raportu research (bez list źródeł). Wyjście: treść issue (Markdown)
z werdyktem, obserwacjami z dowodami w liczbach i proponowanymi zmianami / eksperymentami - zespół je
przegląda i na ich podstawie stroi silnik. Zamknięty poprzedni przegląd (treść + komentarze) idzie do
promptu, żeby model wiedział, co już zrobiono albo odrzucono.

Odcisk (fingerprint) = wersja silnika + ostatni miesiąc danych + wyniki (zaokrąglone) + kalibracja.

`sync` decyduje, co zrobić z issue (jedno otwarte naraz, bez duplikatów):
- brak otwartego: nowe issue - z przeglądem LLM, a gdy LLM jest niedostępny (billing, przeciążenie,
  autoryzacja, sieć, odmowa) albo nie ma poświadczeń - z wyłuskanymi raportami i stanem llm=pending;
  pominięte, gdy ostatni zamknięty przegląd ma ten sam odcisk (archiwa są miesięczne);
- otwarte z llm=pending i LLM dostępny: przegląd dopisany komentarzem;
- otwarte, raporty się zmieniły: nowe raporty komentarzem (LLM nie jest wołany, póki zespół nie
  zamknie issue - koszt);
- otwarte, te same raporty: tylko licznik potwierdzeń w treści (bez komentarza, bez powiadomień).
Stan issue siedzi w ukrytym komentarzu HTML w jego treści.

    python -m src.quant.review fingerprint --calibration quant-calibration --research quant-research
    python -m src.quant.review sync --open open.md --previous prev.md --llm --out quant-review
"""

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .generator.settings import PRICES

MODEL = "claude-opus-5-5"
MAX_TOKENS = 16_000
MARKER = "quant-review fingerprint="
LABEL = "quant-review"
FOOTER = "<!-- quant-review footer -->"
STATE_RE = re.compile(r"<!-- quant-review state=(\{.*?\}) -->")
MAX_REPORT_CHARS = 25_000          # issue body limit is 65 536 characters, two reports + summary must fit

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


class LLMUnavailable(Exception):
    """LLM gave no review for a reason outside this code: billing, overload, auth, network, refusal."""


async def review(llm: Any, calibration, research, previous: Optional[str], run_url: Optional[str]) -> Dict[str, str]:
    try:
        result = await llm.complete_structured(SYSTEM, prompt(calibration, research, previous), SCHEMA,
                                               "quant_review", MODEL, MAX_TOKENS, effort="high")
    except Exception as e:
        if _is_api_error(e):
            raise LLMUnavailable(f"{type(e).__name__}: {str(e)[:300]}") from e
        raise
    if result.error or not result.data:
        raise LLMUnavailable(f"LLM review failed: {result.error}")
    fp = fingerprint(calibration, research)
    body = render(result.data, fp, result.model, result.input_tokens, result.output_tokens, run_url)
    return {"title": result.data["title"], "body": body, "fingerprint": fp}


def _is_api_error(e: Exception) -> bool:
    """Errors of the Anthropic SDK (HTTP status, connection, credentials/federation) - not bugs in this code."""
    try:
        import anthropic
    except ImportError:                                    # pragma: no cover - SDK is a dependency
        return False
    return isinstance(e, anthropic.AnthropicError)


# ─────────────────────────── issue without the LLM ───────────────────────────

def _pct(x: Any) -> str:
    return f"{x * 100:.1f}%" if isinstance(x, (int, float)) else "?"


def _num(x: Any, digits: int = 2) -> str:
    return f"{x:.{digits}f}" if isinstance(x, (int, float)) else "-"


def key_numbers(calibration: Optional[Dict[str, Any]], research: Optional[Dict[str, Any]]) -> List[str]:
    """The numbers the team looks at first, pulled out of both report.json files."""
    lines: List[str] = []
    if calibration:
        noise = calibration.get("noise", {})
        recall: Dict[str, List[int]] = {}
        for p in calibration.get("planted", []):
            hit = recall.setdefault(f"{p.get('ic')}", [0, 0])
            hit[0] += p.get("outcome") == "validated"
            hit[1] += 1
        rec = ", ".join(f"IC {ic}: {h}/{n}" for ic, (h, n) in sorted(recall.items())) or "-"
        lines += [f"- **Kalibracja sita** (silnik v{calibration.get('engine_version')}): fałszywe alarmy na szumie "
                  f"{_pct(noise.get('false_positive_rate'))} ({noise.get('validated')}/{noise.get('candidates')}), "
                  f"wykrycie wszczepionego sygnału {rec}, odwrócona kontrola przeszła: "
                  f"{calibration.get('control_validated')}."]
        if calibration.get("failures"):
            lines.append(f"  - ⚠️ niespełnione wymagania kalibracji: {'; '.join(map(str, calibration['failures']))}")
    else:
        lines.append("- **Kalibracja sita:** brak raportu (job nie zostawił report.json).")
    if research:
        data, periods = research.get("data", {}), research.get("periods", {})
        results = research.get("results", [])
        lines.append(f"- **Raport research** (silnik v{research.get('engine_version')}): dane "
                     f"{data.get('first_month')} → {data.get('last_month')}, "
                     f"DEV {' → '.join(periods.get('dev', []))}, "
                     f"VALIDATION {' → '.join(periods.get('validation', []))}, {len(results)} wzorów.")
        passed = [r for r in results if r.get("outcome") == "validated"]
        for r in passed:
            dev, val = r.get("dev") or {}, r.get("validation") or {}
            lines.append(f"  - ✅ przeszedł sito: **{r.get('name')}** `{r.get('formula')}` - DEV Sharpe "
                         f"{_num(dev.get('sharpe_net'))}, rank IC {_num(dev.get('rank_ic_mean'), 4)}, deflated "
                         f"Sharpe {_num(dev.get('deflated_sharpe'))}; VALIDATION Sharpe {_num(val.get('sharpe_net'))}")
        if not passed:
            lines.append("  - żaden wzór nie przeszedł sita.")
        for group, stages in (research.get("summary") or {}).items():
            lines.append(f"  - {group}: " + ", ".join(f"{k} {v}" for k, v in stages.items() if v))
    else:
        lines.append("- **Raport research:** brak raportu (job nie zostawił report.json).")
    return lines


def fallback(calibration, research, reports: Dict[str, Optional[str]], reason: str,
             run_url: Optional[str]) -> Dict[str, str]:
    """Issue with the reports only, when the LLM gives no review."""
    fp = fingerprint(calibration, research)
    passed = [r.get("name") for r in (research or {}).get("results", []) if r.get("outcome") == "validated"]
    fp_rate = (calibration or {}).get("noise", {}).get("false_positive_rate")
    title = (f"raporty bez przeglądu LLM - sito: {len(passed)} wzór(y) przeszło, "
             f"fałszywe alarmy {_pct(fp_rate)}")
    lines = [f"{UNAVAILABLE_PREFIX} - {reason}", "",
             "Poniżej najważniejsze liczby i pełne raporty. Przegląd LLM dopisze się komentarzem, gdy LLM będzie "
             "znów dostępny.", "", "## Najważniejsze liczby", ""] + key_numbers(calibration, research) + [""]
    for name, text in reports.items():
        if text:
            cut = text if len(text) <= MAX_REPORT_CHARS else text[:MAX_REPORT_CHARS] + "\n\n_(ucięte)_"
            lines += [f"<details><summary>{name}</summary>", "", cut.strip(), "", "</details>", ""]
    lines += ["---", f"Raporty: {run_url or 'artefakty przebiegu quant-nightly'}. "
              "Zamknij issue (z komentarzem, co zrobiono / odrzucono), żeby następna noc mogła dodać kolejne.",
              f"<!-- {MARKER}{fp} -->"]
    return {"title": title, "body": "\n".join(lines) + "\n", "fingerprint": fp}


# ─────────────────────────── issue state and sync ───────────────────────────

def parse_state(body: Optional[str]) -> Optional[Dict[str, Any]]:
    """Hidden state of an issue written by this module; legacy issues only have the fingerprint marker."""
    if not body:
        return None
    m = STATE_RE.search(body)
    if m:
        try:
            return json.loads(m.group(1))
        except ValueError:
            pass
    legacy = re.search(re.escape(MARKER) + r"([0-9a-f]+)", body)
    return {"latest": legacy.group(1), "seen": 1, "llm": "done"} if legacy else None


UNAVAILABLE_PREFIX = "**Przegląd LLM:** ⚪ niedostępny"


def mark_reviewed(body: str) -> str:
    """Header of a reports-only issue once its review has been added as a comment (the reports stay)."""
    lines = body.split("\n")
    for i, line in enumerate(lines):
        if line.startswith(UNAVAILABLE_PREFIX):
            lines[i] = ("**Przegląd LLM:** 🟢 dostępny w komentarzu poniżej. Raporty, które czekały na przegląd, "
                        "zostają tu bez zmian.")
            if i + 2 < len(lines) and lines[i + 2].startswith("Poniżej najważniejsze liczby"):
                lines[i + 2] = "Poniżej najważniejsze liczby i pełne raporty."
            break
    return "\n".join(lines)


def with_state(body: str, state: Dict[str, Any], run_url: Optional[str]) -> str:
    """Body with its footer (visible confirmation line + hidden state) replaced."""
    content = body.split(FOOTER)[0].rstrip()
    seen = f"Te same raporty potwierdzone w {state['seen']} nocnych przebiegach, ostatnio {state['last']}"
    seen += f" ([przebieg]({run_url}))." if run_url else "."
    return "\n".join([content, "", FOOTER, f"_{seen}_",
                      f"<!-- quant-review state={json.dumps(state, sort_keys=True)} -->"]) + "\n"


async def sync(calibration, research, reports: Dict[str, Optional[str]], open_body: Optional[str],
               previous: Optional[str], run_url: Optional[str], llm_factory: Optional[Callable[[], Any]],
               force: bool = False, today: Optional[str] = None) -> Dict[str, Any]:
    """What to do with the review issue: create | comment | bump | skip, with the texts to send."""
    today = today or dt.date.today().isoformat()
    fp = fingerprint(calibration, research)

    async def try_llm(prev: Optional[str]):
        if llm_factory is None:
            return None, "brak poświadczeń Anthropic w repozytorium"
        try:
            return await review(llm_factory(), calibration, research, prev, run_url), None
        except LLMUnavailable as e:
            return None, str(e)

    if open_body is not None:
        state = parse_state(open_body) or {"latest": None, "seen": 0, "llm": "done"}
        if state.get("llm") == "pending" and llm_factory is not None:
            out, _ = await try_llm(None)
            if out:
                new = {"latest": fp, "seen": 1, "last": today, "llm": "done"}
                return {"action": "comment", "title": out["title"], "status": "ok",
                        "comment": "## Przegląd LLM\n\n" + out["body"],
                        "body": with_state(mark_reviewed(open_body), new, run_url)}
        if state.get("latest") != fp:
            fb = fallback(calibration, research, reports, "issue jest otwarte - LLM czeka na jego zamknięcie"
                          if state.get("llm") != "pending" else "nadal niedostępny", run_url)
            new = {**state, "latest": fp, "seen": 1, "last": today}
            return {"action": "comment", "title": None, "status": "reports",
                    "comment": "## Nowe raporty\n\n" + fb["body"], "body": with_state(open_body, new, run_url)}
        new = {**state, "seen": int(state.get("seen") or 0) + 1, "last": today}
        return {"action": "bump", "title": None, "status": "bump", "comment": None,
                "body": with_state(open_body, new, run_url)}

    last = parse_state(previous)
    if not force and last and last.get("latest") == fp:
        if last.get("llm") != "pending":
            return {"action": "skip", "title": None, "status": "unchanged", "comment": None, "body": None}
        # closed while still waiting for the LLM: these reports never got a review - try again, but an
        # unavailable LLM must not open a copy of the issue that was just closed
        out, reason = await try_llm(previous)
        if out is None:
            return {"action": "skip", "title": None, "status": "unchanged", "comment": None, "body": None,
                    "reason": reason}
    else:
        out, reason = await try_llm(previous)
    llm = "done" if out else "pending"
    if out is None:
        out = fallback(calibration, research, reports, reason, run_url)
    state = {"latest": fp, "seen": 1, "last": today, "llm": llm}
    return {"action": "create", "title": out["title"], "status": "ok" if llm == "done" else "pending",
            "comment": None, "body": with_state(out["body"], state, run_url), "reason": reason}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LLM review of the nightly quant reports")
    parser.add_argument("command", choices=("fingerprint", "sync"))
    parser.add_argument("--calibration", type=Path, default=Path("quant-calibration"))
    parser.add_argument("--research", type=Path, default=Path("quant-research"))
    parser.add_argument("--previous", type=Path, help="Markdown of the last closed review with its comments")
    parser.add_argument("--open", type=Path, help="body of the open review issue, if there is one")
    parser.add_argument("--llm", action="store_true", help="Anthropic credentials are configured - try the LLM")
    parser.add_argument("--force", action="store_true", help="new issue even if the last closed one has these reports")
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
    def read(path: Optional[Path]) -> Optional[str]:
        return path.read_text(encoding="utf-8") if path and path.is_file() else None

    def factory():
        from ..api.api_fabric import ApiFabric             # composition: klient Anthropic z src/api
        return ApiFabric().get_anthropic_api()

    reports = {"Raport kalibracji sita": read(args.calibration / "report.md"),
               "Raport research (prawdziwe dane)": read(args.research / "report.md")}
    out = asyncio.run(sync(calibration, research, reports, read(args.open), read(args.previous), args.run_url,
                           factory if args.llm else None, force=args.force))
    for name, key in (("action.txt", "action"), ("status.txt", "status"), ("title.txt", "title"),
                      ("body.md", "body"), ("comment.md", "comment"), ("reason.txt", "reason")):
        path = args.out / name
        if out.get(key):
            path.write_text(str(out[key]).strip() + "\n", encoding="utf-8")
        elif path.exists():
            path.unlink()
    print(f"action={out['action']} status={out['status']}" + (f" reason={out['reason']}" if out.get("reason") else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
