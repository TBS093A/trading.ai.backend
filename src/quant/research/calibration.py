"""
Kalibracja sita metodą Monte Carlo (sekcja 7 projektu): czy progi odróżniają sygnał od szumu.

1. Fałszywe alarmy: rynki syntetyczne bez żadnej przewidywalności (czynnik rynkowy z betami + szum
   idiosynkratyczny, funding, wolumeny). Każdy wzór, który tu przejdzie sito, jest fałszywym odkryciem.
   Kandydaci: 17 baseline'ów + losowe wzory z gramatyki (te same co generator `random`).
2. Czułość: ten sam rynek z wszczepionym sygnałem o znanym IC. Pole `trades` niesie dzienny sygnał s
   (AR(1), żeby obrót był realny), a stopy zwrotu następnego dnia dostają dryf k·s. Wzór `rank(trades)`
   powinien przechodzić sito tym częściej, im większe IC; `-rank(trades)` (kontrola) nigdy.

Sito, backtest i progi są dokładnie te same co w produkcji (offline_context + default_stages).
Wynik: odsetek fałszywych alarmów, czułość per IC, etapy odrzuceń. Raport nocny (quant-nightly.yml)
pada, gdy fałszywych alarmów jest za dużo albo kontrola przechodzi.

    python -m src.quant.research.calibration --out quant-calibration [--panels 4 --random 40]
"""

import argparse
import json
import math
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..market_data import Panel
from .backtest import ENGINE_VERSION, HOUR_MS
from .baselines import hand_written, random_candidates
from .offline import evaluate_all, offline_context, stage_counts
from .settings import ResearchSettings

DAY_MS = 24 * HOUR_MS
START_MS = 1_577_836_800_000                # 2020-01-01 UTC
PLANTED = "rank(trades)"
CONTROL = "-rank(trades)"


@dataclass(frozen=True)
class MarketSpec:
    days: int = 420
    assets: int = 30
    market_vol_day: float = 0.035
    idio_vol_day: float = 0.045
    planted_ic: float = 0.0               # IC (Pearson) dziennego sygnału z kolejnym dniem stóp idiosynkratycznych
    signal_persistence: float = 0.95      # AR(1) sygnału z dnia na dzień
    funding_mean: float = 0.0001
    funding_vol: float = 0.0001


def synthetic_market(spec: MarketSpec, seed: int) -> Panel:
    """Panel godzinowy w formacie market_data.Panel, z BTCUSDT jako aktywem rynkowym (beta 1)."""
    rng = np.random.default_rng(seed)
    T, N = spec.days * 24, spec.assets
    times = START_MS + np.arange(T, dtype=np.int64) * HOUR_MS
    symbols = ("BTCUSDT",) + tuple(f"S{i:02d}USDT" for i in range(1, N))
    beta = np.concatenate([[1.0], rng.uniform(0.6, 1.6, N - 1)])

    hourly = math.sqrt(24)
    log_ret = (rng.normal(0, spec.market_vol_day / hourly, T)[:, None] * beta
               + rng.normal(0, spec.idio_vol_day / hourly, (T, N)))
    log_ret[:, 0] = rng.normal(0, spec.market_vol_day / hourly, T)       # BTC = sam rynek

    # dzienny sygnał AR(1), przekrojowo ustandaryzowany; znany od początku dnia d, przewiduje dzień d+1
    days = spec.days
    s = np.empty((days, N))
    s[0] = rng.normal(size=N)
    rho = spec.signal_persistence
    for d in range(1, days):
        s[d] = rho * s[d - 1] + math.sqrt(1 - rho ** 2) * rng.normal(size=N)
    z = (s - s.mean(axis=1, keepdims=True)) / s.std(axis=1, keepdims=True)
    if spec.planted_ic:
        ic = spec.planted_ic
        k = ic * spec.idio_vol_day / math.sqrt(1 - ic ** 2)                 # dryf dzienny na 1 sigmę sygnału
        drift = np.zeros((T, N))
        drift[24:] = np.repeat(z[:-1] * k / 24, 24, axis=0)                 # dzień d+1 <- sygnał z dnia d
        drift[:, 0] = 0.0
        log_ret += drift

    close = 100.0 * np.exp(np.cumsum(log_ret, axis=0))
    open_ = np.vstack([np.full((1, N), 100.0), close[:-1]])
    wiggle = np.abs(rng.normal(0, 0.002, (T, N)))
    quote_volume = np.exp(rng.normal(16, 0.5, (T, N))) * np.linspace(3, 1, N)
    trades = np.repeat(1000.0 * np.exp(0.5 * z), 24, axis=0)                 # sygnał (dodatni, rank niezmienniczy)
    settle = (times + HOUR_MS) % (8 * HOUR_MS) == 0
    rates = rng.normal(spec.funding_mean, spec.funding_vol, (int(settle.sum()), N))
    funding = np.full((T, N), np.nan)
    funding[settle] = rates
    funding = _ffill(funding)
    fields = {"open": open_, "high": np.maximum(open_, close) * (1 + wiggle),
              "low": np.minimum(open_, close) * (1 - wiggle), "close": close,
              "volume": quote_volume / close, "quote_volume": quote_volume, "trades": trades,
              "taker_buy_quote_volume": quote_volume * rng.uniform(0.45, 0.55, (T, N)), "funding": funding}
    return Panel(times=times, symbols=symbols, fields=fields, universe=np.ones((T, N), dtype=bool))


def _ffill(x: np.ndarray) -> np.ndarray:
    idx = np.where(~np.isnan(x), np.arange(len(x))[:, None], 0)
    np.maximum.accumulate(idx, axis=0, out=idx)
    out = x[idx, np.arange(x.shape[1])]
    out[np.isnan(x).all(axis=1).cumprod().astype(bool)] = np.nan                # przed pierwszym rozliczeniem
    return out


@dataclass(frozen=True)
class CalibrationSettings:
    panels: int = 4
    random_formulas: int = 40
    baselines: bool = True                # 17 wzorów ręcznych w części "fałszywe alarmy"
    # 0,02 = próg dev_rank_ic (granica wykrywalności), 0,06 = sygnał, który sito musi łapać
    planted_ics: Tuple[float, ...] = (0.02, 0.03, 0.04, 0.06)
    seed: int = 7
    market: MarketSpec = MarketSpec()
    max_false_positive_rate: float = 0.05
    recall_ic: float = 0.06               # przy tym IC sito musi wyłapać sygnał w min_recall przypadków
    min_recall: float = 0.75


@dataclass
class CalibrationReport:
    engine_version: int
    settings: Dict[str, Any]
    noise: Dict[str, Any] = field(default_factory=dict)
    planted: List[Dict[str, Any]] = field(default_factory=list)
    control_validated: int = 0
    failures: List[str] = field(default_factory=list)


def _as_of(panel: Panel, research: ResearchSettings) -> int:
    """HOLDOUT zaczyna się zaraz po końcu panelu - kalibracja go nie potrzebuje, więc nie marnuje danych."""
    return int(panel.times[-1]) + HOUR_MS + research.holdout_days * DAY_MS


def calibrate(settings: CalibrationSettings = CalibrationSettings(),
              research: ResearchSettings = ResearchSettings()) -> CalibrationReport:
    report = CalibrationReport(ENGINE_VERSION, {"calibration": asdict(settings), "thresholds":
                                                asdict(research.thresholds),
                                                "validation_days": research.validation_days,
                                                "neutralize": list(research.neutralize)})
    noise_counts: Dict[str, int] = {}
    false_positives: List[Dict[str, Any]] = []
    total = 0
    recall: Dict[float, List[bool]] = {ic: [] for ic in settings.planted_ics}
    for p in range(settings.panels):
        seed = settings.seed * 1000 + p
        panel = synthetic_market(settings.market, seed)
        ctx = offline_context(panel, research, _as_of(panel, research))
        named = (hand_written() if settings.baselines else []) + random_candidates(settings.random_formulas, seed=seed)
        results = evaluate_all(named, ctx, dedupe=False)
        total += len(results)
        for k, v in stage_counts(results).items():
            noise_counts[k] = noise_counts.get(k, 0) + v
        false_positives += [{"panel_seed": seed, "name": r.name, "formula": r.candidate.formula,
                             "dev_sharpe": r.candidate.metrics.get("dev", {}).get("sharpe_net")}
                            for r in results if r.verdict.outcome == "validated"]
        for ic in settings.planted_ics:
            planted = synthetic_market(MarketSpec(**{**asdict(settings.market), "planted_ic": ic}), seed)
            pctx = offline_context(planted, research, _as_of(planted, research))
            hit, control = evaluate_all([("planted", PLANTED), ("control", CONTROL)], pctx, dedupe=False)
            recall[ic].append(hit.verdict.outcome == "validated")
            report.control_validated += control.verdict.outcome == "validated"
            report.planted.append({"panel_seed": seed, "ic": ic, "outcome": hit.verdict.outcome,
                                   "stage": hit.verdict.stage, "reason": hit.verdict.reason,
                                   "dev": _brief(hit.candidate.metrics.get("dev")),
                                   "validation": _brief(hit.candidate.metrics.get("validation"))})

    fpr = len(false_positives) / total if total else 0.0
    report.noise = {"candidates": total, "validated": len(false_positives), "false_positive_rate": fpr,
                    "rejected_at": noise_counts, "false_positives": false_positives}
    report.settings["recall"] = {str(ic): (sum(v) / len(v) if v else None) for ic, v in recall.items()}
    if fpr > settings.max_false_positive_rate:
        report.failures.append(f"false positive rate {fpr:.1%} > {settings.max_false_positive_rate:.1%}")
    if report.control_validated:
        report.failures.append(f"sign-flipped control validated {report.control_validated}x")
    hits = recall.get(settings.recall_ic)
    if hits is not None and sum(hits) / len(hits) < settings.min_recall:
        report.failures.append(f"recall at IC {settings.recall_ic} = {sum(hits) / len(hits):.0%} "
                               f"< {settings.min_recall:.0%}")
    return report


def _brief(m: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    keys = ("rank_ic_mean", "icir", "sharpe_net", "turnover", "coverage", "n_periods", "deflated_sharpe")
    return {k: m.get(k) for k in keys} if m else None


def markdown(report: CalibrationReport) -> str:
    n = report.noise
    recall = report.settings["recall"]
    lines = ["# Quant sieve calibration (Monte Carlo)", "",
             f"Engine v{report.engine_version}. Synthetic markets without predictability: "
             f"**{n['validated']} / {n['candidates']}** candidates validated "
             f"(false positive rate **{n['false_positive_rate']:.1%}**).", "",
             "| Rejected at | " + " | ".join(n["rejected_at"]) + " |",
             "| --- | " + " | ".join("---:" for _ in n["rejected_at"]) + " |",
             "| candidates | " + " | ".join(str(v) for v in n["rejected_at"].values()) + " |", "",
             "Planted signal `rank(trades)` (recall = share of panels where the sieve validated it):", "",
             "| IC | recall |", "| ---: | ---: |"]
    lines += [f"| {ic} | {'—' if r is None else format(r, '.0%')} |" for ic, r in recall.items()]
    lines += ["", f"Sign-flipped control validated: **{report.control_validated}**.", ""]
    lines += (["**FAILED:** " + "; ".join(report.failures)] if report.failures else ["All calibration checks passed."])
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Monte Carlo calibration of the quant sieve")
    parser.add_argument("--out", type=Path, default=Path("quant-calibration"))
    parser.add_argument("--panels", type=int, default=CalibrationSettings.panels)
    parser.add_argument("--random", type=int, default=CalibrationSettings.random_formulas)
    parser.add_argument("--seed", type=int, default=CalibrationSettings.seed)
    args = parser.parse_args(argv)
    settings = CalibrationSettings(panels=args.panels, random_formulas=args.random, seed=args.seed)
    report = calibrate(settings, ResearchSettings.from_env())
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(asdict(report), indent=2, default=float) + "\n",
                                          encoding="utf-8")
    (args.out / "report.md").write_text(markdown(report), encoding="utf-8")
    print(markdown(report))
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(main())
