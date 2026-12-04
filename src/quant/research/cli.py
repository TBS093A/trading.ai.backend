"""Run quant backtests from the command line using archived public market data."""

import argparse
import csv
import json
import math
import os
import re
from dataclasses import asdict, replace
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

from ..formula import FormulaError, compile_formula, evaluate
from ..market_data import HOUR_MS, MarketDataError, Panel
from ..market_data.archive import archive_panel, latest_archive_month, month_time, shift_month
from ..portfolio import MIN_ASSETS
from .backtest import market_column
from . import (ENGINE_VERSION, CostModel, Period, ResearchSettings, core_metrics, hand_written,
               random_candidates, run_backtest, walk_forward)

DEFAULT_SYMBOLS = "BTCUSDT,ETHUSDT,BNBUSDT,SOLUSDT,XRPUSDT,DOGEUSDT,ADAUSDT,LINKUSDT"
METRICS = ("total_return", "sharpe_net", "max_drawdown", "rank_ic_mean", "turnover", "coverage", "n_periods")


def parse_symbols(raw: str) -> tuple[str, ...]:
    symbols = tuple(symbol.strip().upper() for symbol in raw.split(","))
    if not MIN_ASSETS <= len(symbols) <= 20 or len(set(symbols)) != len(symbols):
        raise ValueError(f"Provide {MIN_ASSETS} to 20 distinct comma-separated USDT-M symbols.")
    if any(not re.fullmatch(r"[A-Z0-9]{2,20}USDT", symbol) for symbol in symbols):
        raise ValueError("Each symbol must be a Binance USDT-M symbol such as BTCUSDT.")
    return tuple(sorted(symbols))


def report_periods(start: int, end: int, settings: ResearchSettings) -> list[Period]:
    periods = [Period("full", start, end)]
    split = walk_forward(start, end, settings.validation_days, settings.holdout_days)
    if split.dev.end - start >= 2 * settings.rebalance_hours * HOUR_MS:
        periods.extend((split.dev, split.validation, replace(split.holdout, end=end)))
    return periods


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def backtest_period(score, panel, period, settings):
    stop = int(np.searchsorted(panel.times, period.end))
    prefix = Panel(panel.times[:stop], panel.symbols, {k: v[:stop] for k, v in panel.fields.items()},
                   panel.universe[:stop])
    return run_backtest(score[:stop], prefix, settings, market_column(prefix.symbols), start_time=period.start)


def _markdown(report) -> str:
    lines = [
        "# Quant backtest",
        "",
        f"UTC date range: `{report['start']}` through `{report['end_exclusive']}` (exclusive).",
        f"Fixed universe: {', '.join(report['symbols'])}.",
        "",
        "| Formula | Period | Net return | Net Sharpe | Max drawdown | Rank IC | Turnover | Coverage | Periods |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    formats = (".2%", ".2f", ".2%", ".3f", ".2%", ".2%", "d")
    for row in report["results"]:
        cells = [row["name"], row["period"]]
        for key, spec in zip(METRICS, formats):
            value = row["metrics"][key]
            cells.append("—" if value is None else format(value, spec))
        lines.append("| " + " | ".join(cells) + " |")
    if len(report["periods"]) == 1:
        lines.extend(("", "History is too short for the configured DEV / VALIDATION / HOLDOUT windows."))
    lines.extend(("", "This exploratory run exposes all reported windows. Each window starts flat and excludes "
                   "positions whose scheduled exit falls outside it. See report.json for source hashes and settings."))
    return "\n".join(lines) + "\n"


def run(args) -> dict:
    symbols = parse_symbols(args.symbols)
    if not 1 <= args.months <= 24 or not 0 <= args.random_count <= 30:
        raise ValueError("Months must be between 1 and 24, and random count between 0 and 30.")
    if any(not math.isfinite(value) or not 0 <= value <= 100 for value in (args.fee_bps, args.slippage_bps)):
        raise ValueError("Fee and slippage must each be between 0 and 100 basis points.")

    candidates = [("Custom", args.formula)] if args.formula.strip() else hand_written()
    candidates += [(f"Random {i}", formula) for i, (_, formula) in
                   enumerate(random_candidates(args.random_count, seed=42), 1)]
    formulas = [(name, compile_formula(formula)) for name, formula in candidates]

    today = datetime.now(timezone.utc).date()
    if args.end_month:
        if not re.fullmatch(r"\d{4}-\d{2}", args.end_month):
            raise ValueError("End month must be YYYY-MM.")
        final_month = date.fromisoformat(f"{args.end_month}-01")
        if not date(2019, 9, 1) <= final_month < today.replace(day=1):
            raise ValueError("End month must be a completed Binance Futures month.")
    else:
        final_month = latest_archive_month("BTCUSDT", today)
    start = month_time(shift_month(final_month, 1 - args.months))
    end = month_time(shift_month(final_month, 1))
    # Keep one extra hour for the first rebalance's signal candle and one for the prior funding observation.
    warmup = max(formula.complexity.warmup for _, formula in formulas)
    panel, sources = archive_panel(symbols, start - (warmup + 9) * HOUR_MS, end)

    settings = ResearchSettings()
    backtest = replace(settings.backtest, costs=CostModel(fee=args.fee_bps / 10_000,
                                                         slippage=args.slippage_bps / 10_000))
    periods = report_periods(start, end, settings)
    report = {
        "revision": args.revision, "engine_version": ENGINE_VERSION, "numpy_version": np.__version__,
        "source": "Binance Data Vision USDT-M Futures monthly", "archive_files": sources,
        "symbols": symbols, "universe": "fixed", "start": _iso(start), "end_exclusive": _iso(end),
        "settings": asdict(backtest), "random_seed": 42,
        "periods": [{"name": p.name, "start": _iso(p.start), "end_exclusive": _iso(p.end)} for p in periods],
        "results": [],
    }

    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / "returns.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("formula", "fingerprint", "period", "rebalance_utc", "net", "gross", "cost", "funding",
                         "turnover", "equity"))
        for name, formula in formulas:
            score = evaluate(formula.node, panel)
            for period in periods:
                result = backtest_period(score, panel, period, backtest)
                report["results"].append({"name": name, "period": period.name, **formula.as_dict(),
                                          "metrics": core_metrics(result, backtest.rebalance_hours)})
                equity = np.cumprod(1 + result.net)
                for i, timestamp in enumerate(result.times):
                    writer.writerow((name, formula.fingerprint, period.name, _iso(timestamp), result.net[i],
                                     result.gross[i], result.cost[i], result.funding[i], result.turnover[i], equity[i]))
    (args.output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    (args.output / "report.md").write_text(_markdown(report), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--formula", default="", help="DSL formula. Empty runs the built-in baselines.")
    parser.add_argument("--symbols", default=DEFAULT_SYMBOLS, help="Fixed comma-separated Binance USDT-M universe.")
    parser.add_argument("--end-month", default="", help="Last included UTC month, YYYY-MM. Empty auto-detects.")
    parser.add_argument("--months", type=int, default=12)
    parser.add_argument("--random-count", type=int, default=0, help="Number of seeded random baselines.")
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--slippage-bps", type=float, default=2.0)
    parser.add_argument("--output", type=Path, default=Path("quant-backtest"))
    parser.add_argument("--revision", default=os.getenv("GITHUB_SHA"))
    args = parser.parse_args()
    try:
        run(args)
    except (ValueError, FormulaError, MarketDataError, OSError) as exc:
        parser.exit(1, f"Quant backtest failed: {exc}\n")
    print(f"Reports written to {args.output}")


if __name__ == "__main__":
    main()
