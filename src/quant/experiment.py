"""
Ręczny eksperyment z własnymi wzorami DSL na prawdziwych danych - bez deploya, bazy i sekretów
(workflow quant-experiment.yml):

1. te same dane co raport nocny: archiwa Binance Data Vision, uniwersum w czasie, panel kończy się przed
   HOLDOUT (nie jest ładowany - zostaje dla procedury promocji);
2. każdy wzór przez to samo sito i ten sam silnik (bez dedupe), na tym samym panelu i z tymi samymi
   kosztami - wyniki są porównywalne między wzorami w jednym przebiegu;
3. wynik tylko z DEV i VALIDATION:
   - report.json - metryki, fingerprint wzoru, ustawienia, wersja silnika, sumy SHA-256 archiwów,
   - report.md - tabela porównawcza (do GITHUB_STEP_SUMMARY),
   - series.csv - per rebalans: wzór, okres, zwrot brutto, funding, koszt, netto, obrót, kapitał.

    python -m src.quant.experiment --formula 'rank(ts_sum(returns, 168))' [--formula ...] \
        [--end-month 2026-11 --months 18 --fee 0.0005 --slippage 0.0002 --baselines] --out quant-experiment
"""

import argparse
import csv
import json
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .market_data import MarketDataSettings
from .market_data.adapters.data_vision import DataVisionHistory
from .nightly import CANDIDATES, _brief, _fmt, _iso, data_section, dsr_section, periods_section, research_window
from .research import ENGINE_VERSION, ResearchSettings, hand_written
from .research.offline import Evaluated, batch_deflated_sharpe, evaluate_all

SERIES_COLUMNS = ("name", "fingerprint", "period", "time", "gross", "funding", "cost", "net", "turnover",
                  "equity")


def parse_month(label: str) -> int:
    """'YYYY-MM' -> początek miesiąca (ms UTC)."""
    try:
        d = datetime.strptime(label.strip(), "%Y-%m").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError(f"month must be YYYY-MM, got {label!r}") from None
    return int(d.timestamp() * 1000)


def parse_formulas(texts: Sequence[str]) -> List[Tuple[str, str]]:
    """Wzory z argumentów: jeden wzór na linię albo rozdzielone ';' (pole formularza GitHub jest
    jednoliniowe); # = komentarz. Nazwa = 'name: wzór' albo sam wzór."""
    out = []
    for text in texts:
        for line in text.replace(";", "\n").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, sep, formula = line.partition(": ")
            out.append((name.strip(), formula.strip()) if sep and "(" not in name else (line, line))
    return out


def series_rows(r: Evaluated, hold_hours: int) -> List[Dict[str, Any]]:
    """Szeregi DEV i VALIDATION (te same granice co metryki sita), kapitał od 1 w każdym okresie."""
    c = r.candidate
    if c.result is None or not c.metrics:
        return []
    rows = []
    for period in ("dev", "validation"):
        m = c.metrics.get(period) or {}
        if "start" not in m:
            continue
        sub = c.result.between(m["start"], m["end"], hold_hours)
        equity = np.cumprod(1.0 + np.nan_to_num(sub.net))
        for i in range(len(sub.times)):
            rows.append({"name": r.name, "fingerprint": c.compiled.fingerprint, "period": period,
                         "time": datetime.fromtimestamp(int(sub.times[i]) / 1000, tz=timezone.utc)
                         .strftime("%Y-%m-%dT%H:%MZ"),
                         "gross": float(sub.gross[i]), "funding": float(sub.funding[i]), "cost": float(sub.cost[i]),
                         "net": float(sub.net[i]), "turnover": float(sub.turnover[i]), "equity": float(equity[i])})
    return rows


def experiment_report(history: DataVisionHistory, now_ms: int, formulas: Sequence[Tuple[str, str]],
                      end_month: Optional[int] = None, months: int = 18, baselines: bool = False,
                      symbols: Sequence[str] = CANDIDATES, settings: ResearchSettings = ResearchSettings(),
                      market: MarketDataSettings = MarketDataSettings()) -> Tuple[Dict[str, Any], List[Dict]]:
    if not formulas and not baselines:
        raise ValueError("give at least one formula or --baselines")
    latest = history.latest_month(now_ms)
    if end_month is not None:
        if end_month > latest:
            raise ValueError(f"{_iso(end_month)[:7]} has no published monthly archive yet "
                             f"(latest {_iso(latest)[:7]})")
        latest = end_month
    w = research_window(history, latest, symbols, months, settings, market)

    named = list(formulas) + (list(hand_written()) if baselines else [])
    results = evaluate_all(named, w.ctx, dedupe=False)
    n_trials = batch_deflated_sharpe(results, w.ctx)                # DSR niezależny od kolejności wzorów
    rows, series = [], []
    for i, r in enumerate(results):
        c = r.candidate
        rows.append({"generator": "formula" if i < len(formulas) else "baseline", "name": r.name,
                     "formula": c.formula, "fingerprint": c.compiled.fingerprint if c.compiled else None,
                     "outcome": r.verdict.outcome, "stage": r.verdict.stage, "reason": r.verdict.reason,
                     "dev": _metrics(c.metrics.get("dev")), "validation": _metrics(c.metrics.get("validation"))})
        series += series_rows(r, w.ctx.settings.rebalance_hours)
    report = {
        "engine_version": ENGINE_VERSION,
        "generated_at": _iso(now_ms),
        "data": data_section(history, w, symbols),
        "periods": periods_section(w),
        "settings": {"months": months, "end_month": _iso(latest)[:7], "rebalance_hours": settings.rebalance_hours,
                     "fee": settings.fee, "slippage": settings.slippage, "neutralize": list(settings.neutralize),
                     "validation_days": settings.validation_days, "holdout_days": settings.holdout_days,
                     "thresholds": settings.thresholds.__dict__},
        "deflated_sharpe": dsr_section(n_trials),
        "results": rows,
    }
    return report, series


def _metrics(m: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    brief = _brief(m)
    if brief is not None:
        for k in ("annual_return", "cost_annual", "funding_annual", "sharpe_gross", "n_trials"):
            if k in m:
                brief[k] = m[k]
    return brief


def markdown(report: Dict[str, Any]) -> str:
    d, p, s = report["data"], report["periods"], report["settings"]
    lines = [
        "# Quant experiment (real data, DEV + VALIDATION)", "",
        f"Engine v{report['engine_version']}, Binance Data Vision {d['first_month']} – {d['last_month']}, "
        f"fee {s['fee']:.4%}, slippage {s['slippage']:.4%} per unit of turnover.",
        f"DEV {p['dev'][0]} – {p['dev'][1]}, VALIDATION {p['validation'][0]} – {p['validation'][1]}; "
        f"HOLDOUT from {p['holdout_hidden_from']} is not loaded (promotion only).",
        f"Deflated Sharpe counts the {report['deflated_sharpe']['n_trials']} distinct formulas of this run "
        "(order-independent).", "",
        "| Formula | DEV net/yr | DEV Sharpe | DEV DSR | DEV max DD | VAL net/yr | VAL Sharpe | VAL max DD "
        "| Turnover | Coverage | Verdict |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for r in report["results"]:
        dev, val = r["dev"] or {}, r["validation"] or {}
        verdict = "✅ validated" if r["outcome"] == "validated" else f"✗ {r['stage']}: {r['reason'] or ''}".strip()
        label = f"`{r['formula']}`" if r["name"] == r["formula"] else f"{r['name']} (`{r['formula']}`)"
        if r["generator"] == "baseline":
            label = f"{r['name']} (baseline)"
        lines.append(
            f"| {label} | {_fmt(dev.get('annual_return'), '.1%')} | {_fmt(dev.get('sharpe_net'), '.2f')} "
            f"| {_fmt(dev.get('deflated_sharpe'), '.2f')} | {_fmt(dev.get('max_drawdown'), '.1%')} "
            f"| {_fmt(val.get('annual_return'), '.1%')} | {_fmt(val.get('sharpe_net'), '.2f')} "
            f"| {_fmt(val.get('max_drawdown'), '.1%')} | {_fmt(dev.get('turnover'), '.2f')} "
            f"| {_fmt(dev.get('coverage'), '.0%')} | {verdict} |")
    lines += ["", "Series per rebalance: `series.csv` (gross, funding, cost, net, turnover, equity)."]
    return "\n".join(lines) + "\n"


def write_series(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SERIES_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Manual quant formula experiment on Binance Data Vision archives")
    parser.add_argument("--formula", action="append", default=[],
                        help="DSL formula, repeatable; one formula per line, optional 'name: formula'")
    parser.add_argument("--baselines", action="store_true", help="also run the 17 hand-written baselines")
    parser.add_argument("--end-month", default="", help="last closed month YYYY-MM (empty = latest published)")
    parser.add_argument("--months", type=int, default=18)
    parser.add_argument("--fee", type=float, default=None, help="fee per unit of turnover (0.0005 = 5 bps)")
    parser.add_argument("--slippage", type=float, default=None, help="slippage per unit of turnover")
    parser.add_argument("--symbols", default=",".join(CANDIDATES))
    parser.add_argument("--out", type=Path, default=Path("quant-experiment"))
    parser.add_argument("--cache", type=Path, default=Path(".cache/data-vision"))
    args = parser.parse_args(argv)

    settings = ResearchSettings.from_env()
    if args.fee is not None:
        settings = replace(settings, fee=args.fee)
    if args.slippage is not None:
        settings = replace(settings, slippage=args.slippage)
    formulas = parse_formulas(args.formula)
    end_month = parse_month(args.end_month) if args.end_month.strip() else None
    symbols = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip())

    from ..api.api_fabric import ApiFabric                 # composition: jedyny klient HTTP archiwów
    history = DataVisionHistory(ApiFabric().get_binance_data_vision_api(args.cache))
    report, series = experiment_report(history, int(time.time() * 1000), formulas, end_month, args.months,
                                       args.baselines, symbols, settings, MarketDataSettings.from_env())
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=2, default=float) + "\n", encoding="utf-8")
    (args.out / "report.md").write_text(markdown(report), encoding="utf-8")
    write_series(args.out / "series.csv", series)
    print(markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
