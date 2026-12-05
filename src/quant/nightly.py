"""
Nocny raport research na prawdziwych danych, bez bazy i bez /fapi (workflow quant-nightly.yml):

1. historia z archiwów Binance Data Vision (cache na dysku, actions/cache) dla stałej listy kandydatów;
2. uniwersum w czasie jak w produkcji (top N wg wolumenu przed każdym miesiącem);
3. HOLDOUT nie jest nawet ładowany: panel kończy się przed jego początkiem (walk_forward na as_of = koniec
   ostatniego opublikowanego miesiąca);
4. 17 baseline'ów (bez dedupe) + losowe wzory (seed) przez to samo sito co produkcja; księga prób lokalna,
   więc deflated Sharpe liczy N z tego przebiegu;
5. report.json (wszystko, z sumami SHA-256 archiwów) + report.md (podsumowanie do GITHUB_STEP_SUMMARY).

    python -m src.quant.nightly --out quant-research --cache .cache/data-vision [--months 18 --random 30]

Archiwa są miesięczne, więc wynik zmienia się raz w miesiącu albo po zmianie silnika - nocny przebieg to
regresja silnika na prawdziwych danych (cache sprawia, że kosztuje tylko obliczenia).
"""

import argparse
import json
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .market_data import MarketDataSettings, UniverseMember
from .market_data.adapters.data_vision import DataVisionHistory, archive_panel, month_label
from .market_data.universe import month_start, next_month_start
from .research import ENGINE_VERSION, ResearchSettings, hand_written, random_candidates
from .research.backtest import HOUR_MS
from .research.offline import (NotEnoughHistory, batch_deflated_sharpe, evaluate_all, offline_context,
                               stage_counts)
from .research.protocol import Periods, walk_forward
from .research.sieve import SieveContext

# Stała lista kandydatów (płynne perpetuale z długą historią, w tym kilka zdjętych / przemianowanych -
# ich archiwa kończą się w dniu delistingu). Uniwersum to top 30 z nich w każdym miesiącu.
CANDIDATES = (
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "LINKUSDT", "AVAXUSDT",
    "DOTUSDT", "LTCUSDT", "BCHUSDT", "TRXUSDT", "MATICUSDT", "ETCUSDT", "FILUSDT", "ATOMUSDT", "UNIUSDT",
    "NEARUSDT", "APTUSDT", "ARBUSDT", "OPUSDT", "SUIUSDT", "INJUSDT", "AAVEUSDT", "XLMUSDT", "EOSUSDT",
    "ICPUSDT", "1000SHIBUSDT", "1000PEPEUSDT", "WLDUSDT", "TIAUSDT", "SEIUSDT", "FTMUSDT", "RUNEUSDT",
    "SANDUSDT", "GALAUSDT", "LDOUSDT", "HBARUSDT", "TONUSDT",
)
METRIC_KEYS = ("rank_ic_mean", "icir", "sharpe_net", "max_drawdown", "turnover", "coverage", "n_periods",
               "deflated_sharpe", "n_trials")


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _brief(m: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return {k: m.get(k) for k in METRIC_KEYS if k in m} if m else None


@dataclass
class Window:
    """Dane przebiegu: miesiące [start, latest], panel obcięty przed HOLDOUT i kontekst sita."""
    start: int
    latest: int
    periods: Periods
    members: List[UniverseMember]
    sources: List[Dict]
    ctx: SieveContext


def research_window(history: DataVisionHistory, latest: int, symbols: Sequence[str], months: int,
                    settings: ResearchSettings, market: MarketDataSettings) -> Window:
    """Ostatni miesiąc `latest` i `months` miesięcy wstecz. HOLDOUT nie jest ładowany - panel kończy się
    świecę przed nim, więc nic z niego nie trafia do metryk."""
    start = latest
    for _ in range(months - 1):
        start = month_start(start - 1)
    as_of = next_month_start(latest)                       # koniec ostatniego miesiąca
    periods = walk_forward(start, as_of, settings.validation_days, settings.holdout_days)
    if periods.dev.end <= start:
        raise NotEnoughHistory(f"{months} months are not enough for DEV + VALIDATION + HOLDOUT")
    panel, members, sources = archive_panel(history, symbols, start, periods.holdout.start - HOUR_MS, market)
    return Window(start, latest, periods, members, sources, offline_context(panel, settings, as_of))


def data_section(history: DataVisionHistory, w: Window, symbols: Sequence[str]) -> Dict[str, Any]:
    return {"source": "Binance Data Vision USDT-M monthly", "first_month": month_label(w.start),
            "last_month": month_label(w.latest), "candidates": list(symbols), "archives": len(w.sources),
            "downloaded": getattr(history.client, "downloads", None), "sources": w.sources}


def periods_section(w: Window) -> Dict[str, Any]:
    p = w.periods
    return {"dev": [_iso(p.dev.start), _iso(p.dev.end)],
            "validation": [_iso(p.validation.start), _iso(p.validation.end)],
            "holdout_hidden_from": _iso(p.holdout.start)}


def dsr_section(n_trials: int) -> Dict[str, Any]:
    return {"n_trials": n_trials,
            "scope": "distinct formulas evaluated in this run (the whole batch, order-independent); no database"}


def research_report(history: DataVisionHistory, now_ms: int, symbols: Sequence[str] = CANDIDATES,
                    months: int = 18, random_n: int = 30, seed: int = 42,
                    settings: ResearchSettings = ResearchSettings(),
                    market: MarketDataSettings = MarketDataSettings()) -> Dict[str, Any]:
    w = research_window(history, history.latest_month(now_ms), symbols, months, settings, market)
    ctx, members = w.ctx, w.members

    baselines = evaluate_all(hand_written(), ctx, dedupe=False)
    randoms = evaluate_all(random_candidates(random_n, seed=seed), ctx, dedupe=True)
    n_trials = batch_deflated_sharpe(baselines + randoms, ctx)      # DSR niezależny od kolejności wzorów
    rows = []
    for generator, results in (("baseline", baselines), ("random", randoms)):
        for r in results:
            rows.append({"generator": generator, "name": r.name, "formula": r.candidate.formula,
                         "fingerprint": r.candidate.compiled.fingerprint if r.candidate.compiled else None,
                         "outcome": r.verdict.outcome, "stage": r.verdict.stage, "reason": r.verdict.reason,
                         "dev": _brief(r.candidate.metrics.get("dev")),
                         "validation": _brief(r.candidate.metrics.get("validation"))})
    snapshots: Dict[int, List[str]] = {}
    for m in members:
        snapshots.setdefault(m.snapshot_time, []).append(m.symbol)
    return {
        "engine_version": ENGINE_VERSION,
        "generated_at": _iso(now_ms),
        "data": data_section(history, w, symbols),
        "periods": periods_section(w),
        "universe": {month_label(t): sorted(s) for t, s in sorted(snapshots.items())},
        "settings": {"validation_days": settings.validation_days, "holdout_days": settings.holdout_days,
                     "fee": settings.fee, "slippage": settings.slippage, "neutralize": list(settings.neutralize),
                     "thresholds": settings.thresholds.__dict__, "random": random_n, "seed": seed},
        "summary": {"baseline": stage_counts(baselines), "random": stage_counts(randoms)},
        "deflated_sharpe": dsr_section(n_trials),
        "results": rows,
    }


def _fmt(value, spec: str) -> str:
    return "—" if value is None else format(value, spec)


def markdown(report: Dict[str, Any]) -> str:
    d, p, s = report["data"], report["periods"], report["summary"]
    lines = [
        "# Quant research (real data)", "",
        f"Engine v{report['engine_version']}, Binance Data Vision {d['first_month']} – {d['last_month']}, "
        f"{d['archives']} archives ({d['downloaded']} downloaded, rest from cache).",
        f"DEV {p['dev'][0]} – {p['dev'][1]}, VALIDATION {p['validation'][0]} – {p['validation'][1]}; "
        f"HOLDOUT from {p['holdout_hidden_from']} is not loaded.", "",
        f"Baselines validated: **{s['baseline']['validated']} / {sum(s['baseline'].values())}**, "
        f"random formulas validated: **{s['random']['validated']} / {sum(s['random'].values())}**.", "",
        "| Baseline | DEV rank IC | DEV Sharpe | DEV DSR | VAL Sharpe | Turnover | Verdict |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for r in report["results"]:
        if r["generator"] != "baseline":
            continue
        dev, val = r["dev"] or {}, r["validation"] or {}
        verdict = "✅ validated" if r["outcome"] == "validated" else f"✗ {r['stage']}"
        lines.append(f"| {r['name']} | {_fmt(dev.get('rank_ic_mean'), '.4f')} | {_fmt(dev.get('sharpe_net'), '.2f')} "
                     f"| {_fmt(dev.get('deflated_sharpe'), '.2f')} | {_fmt(val.get('sharpe_net'), '.2f')} "
                     f"| {_fmt(dev.get('turnover'), '.2f')} | {verdict} |")
    winners = [r for r in report["results"] if r["generator"] == "random" and r["outcome"] == "validated"]
    if winners:
        lines += ["", "Validated random formulas:", ""] + [f"- `{r['formula']}`" for r in winners]
    lines += ["", "Rejected at (baseline / random): " + ", ".join(
        f"{k} {s['baseline'][k]}/{s['random'][k]}" for k in s["baseline"] if k != "validated")]
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Nightly quant research report on Binance Data Vision archives")
    parser.add_argument("--out", type=Path, default=Path("quant-research"))
    parser.add_argument("--cache", type=Path, default=Path(".cache/data-vision"))
    parser.add_argument("--months", type=int, default=18)
    parser.add_argument("--random", type=int, default=30)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--symbols", default=",".join(CANDIDATES))
    args = parser.parse_args(argv)

    from ..api.api_fabric import ApiFabric                 # composition: jedyny klient HTTP archiwów
    history = DataVisionHistory(ApiFabric().get_binance_data_vision_api(args.cache))
    symbols = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip())
    report = research_report(history, int(time.time() * 1000), symbols, args.months, args.random, args.seed,
                             ResearchSettings.from_env(), MarketDataSettings.from_env())
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=2, default=float) + "\n", encoding="utf-8")
    (args.out / "report.md").write_text(markdown(report), encoding="utf-8")
    print(markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
