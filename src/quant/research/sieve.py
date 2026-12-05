"""
Sito kandydatów (Pipeline / Chain of Responsibility, sekcja 20.4 projektu).

Parse -> Dedupe -> Backtest (DEV + VALIDATION) -> Sanity -> DevGate -> ValidationGate.
Każdy etap zwraca None (dalej) albo powód odrzucenia. Werdykt powstaje zawsze, także przy odrzuceniu na
parserze - serwis zapisuje go w księdze prób (quant_trials), bo liczba prób to podstawa deflated Sharpe.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

import numpy as np

from ..formula import CompiledFormula, FormulaError, compile_formula, evaluate
from ..portfolio import MIN_ASSETS
from ..risk import ExposureCache
from .backtest import HOUR_MS, BacktestResult, BacktestSettings, market_column, run_backtest
from .metrics import breakdown, core_metrics, with_deflated_sharpe
from .protocol import Periods, Spec, Thresholds


@dataclass
class Candidate:
    formula: str
    hypothesis: str = ""
    family: Optional[str] = None                                          # momentum | reversal | ... (LLM)
    parent_hash: Optional[str] = None                                     # mutacja istniejącego wzoru
    compiled: Optional[CompiledFormula] = None
    metrics: Dict[str, Dict[str, Any]] = field(default_factory=dict)     # okres -> metryki
    sr_period: Optional[float] = None                                     # DEV, do księgi prób
    result: Optional[BacktestResult] = None                               # szeregi (krzywa kapitału)


@dataclass
class SieveContext:
    inputs: Any                          # panel (times, fields, universe, symbols) bez danych HOLDOUT
    periods: Periods
    settings: BacktestSettings
    thresholds: Thresholds
    seen: Set[str] = field(default_factory=set)        # fingerprinty już ocenione (dedupe)
    # księga prób bieżącej wersji silnika: fingerprint -> sr_period DEV (wariancja Sharpe'ów do deflated
    # Sharpe, dedupe); history = fingerprinty ocenione w dowolnej wersji - liczą się do N prób
    ledger: Dict[str, Optional[float]] = field(default_factory=dict)
    history: Set[str] = field(default_factory=set)
    data_start: int = 0                  # pierwsza chwila z uniwersum o min. MIN_ASSETS kontraktach
    exposures: Optional[ExposureCache] = None           # ekspozycje faktorów - wspólne dla wszystkich kandydatów

    def __post_init__(self):
        if self.exposures is None:
            self.exposures = ExposureCache(self.inputs, self.settings.risk)


def first_universe_time(inputs, min_assets: int = MIN_ASSETS) -> int:
    rows = np.flatnonzero(np.asarray(inputs.universe, dtype=bool).sum(axis=1) >= min_assets)
    return int(inputs.times[rows[0]]) if len(rows) else int(inputs.times[-1]) + HOUR_MS


@dataclass(frozen=True)
class Verdict:
    outcome: str                         # validated | rejected
    stage: str                           # etap, na którym zapadła decyzja
    reason: Optional[str] = None


class Stage:
    name = "stage"

    def run(self, c: Candidate, ctx: SieveContext) -> Optional[str]:
        raise NotImplementedError


class ParseStage(Stage):
    name = "parse"

    def run(self, c, ctx):
        try:
            c.compiled = compile_formula(c.formula)
        except FormulaError as e:
            return str(e)
        return None


class DedupeStage(Stage):
    name = "dedupe"

    def run(self, c, ctx):
        if c.compiled.fingerprint in ctx.seen:
            return "duplicate of an already evaluated formula"
        ctx.seen.add(c.compiled.fingerprint)
        return None


class BacktestStage(Stage):
    name = "backtest"

    def run(self, c, ctx):
        try:
            score = evaluate(c.compiled.node, ctx.inputs)
            result = run_backtest(score, ctx.inputs, ctx.settings, market_column(ctx.inputs.symbols), ctx.exposures)
        except Exception as e:                       # błąd ewaluacji nie może przerwać przebiegu
            return f"evaluation error: {e}"
        c.result = result
        c.metrics = period_metrics(result, ctx, c.compiled.fingerprint, c.compiled.complexity.warmup)
        c.sr_period = c.metrics["dev"].get("sr_period")
        ctx.ledger[c.compiled.fingerprint] = c.sr_period
        return None


def dev_start(ctx: SieveContext, warmup_hours: int) -> int:
    """DEV zaczyna się, gdy wzór ma pełne okno: pierwszy uniwersum + warmup wzoru (wcześniej score = NaN
    i coverage zaniżałoby się z powodu historii, a nie wzoru)."""
    return max(ctx.periods.dev.start, ctx.data_start + (warmup_hours + 1) * HOUR_MS)


def period_metrics(result: BacktestResult, ctx: SieveContext, fingerprint: str,
                   warmup_hours: int = 0) -> Dict[str, Dict[str, Any]]:
    H = ctx.settings.rebalance_hours
    bounds = {"dev": (dev_start(ctx, warmup_hours), ctx.periods.dev.end),
              "validation": (ctx.periods.validation.start, ctx.periods.validation.end)}
    out = {}
    for name, (start, end) in bounds.items():
        sub = result.between(start, end, H)
        out[name] = {**core_metrics(sub, H), "start": start, "end": end}
    dev = result.between(*bounds["dev"], H)
    # N = różne wzory (ten sam wzór oceniony ponownie nie zawyża N), sam kandydat wliczony, także wzory
    # ocenione tylko w starszej wersji silnika (na tych samych danych to nadal były próby); wariancja
    # Sharpe'ów - tylko z bieżącej wersji (różne wersje nie są porównywalne)
    ledger = {**ctx.ledger, fingerprint: out["dev"]["sr_period"]}
    srs = np.asarray([v for v in ledger.values() if v is not None], dtype=float)
    trials = (len(set(ledger) | ctx.history), float(srs.var(ddof=1)) if len(srs) > 1 else 0.0)
    out["dev"] = with_deflated_sharpe(out["dev"], dev, trials)
    out["dev"]["breakdown"] = breakdown(dev, H)
    return out


class GateStage(Stage):
    def __init__(self, name: str, spec: Spec):
        self.name, self.spec = name, spec

    def run(self, c, ctx):
        failures = self.spec.failures(c.metrics)
        return "; ".join(failures) if failures else None


def default_stages(thresholds: Thresholds) -> List[Stage]:
    return [ParseStage(), DedupeStage(), BacktestStage(), GateStage("sanity", thresholds.sanity()),
            GateStage("dev", thresholds.dev()), GateStage("validation", thresholds.validation())]


class Sieve:
    def __init__(self, stages: Sequence[Stage]):
        self.stages = list(stages)

    def evaluate(self, c: Candidate, ctx: SieveContext) -> Verdict:
        for stage in self.stages:
            reason = stage.run(c, ctx)
            if reason is not None:
                return Verdict("rejected", stage.name, reason)
        return Verdict("validated", self.stages[-1].name)
