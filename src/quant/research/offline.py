"""
Sito bez bazy (raporty nocne, kalibracja Monte Carlo): ten sam kontekst co ResearchService._context,
tylko z panelu w pamięci. Księga prób jest lokalna dla przebiegu (deflated Sharpe liczy N z tego raportu).

Panel jest obcinany przed początkiem HOLDOUT - raport niczego z HOLDOUT nie liczy ani nie pokazuje.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .backtest import HOUR_MS
from .metrics import with_deflated_sharpe
from .protocol import Periods, walk_forward
from .settings import ResearchSettings
from .sieve import Candidate, DedupeStage, Sieve, SieveContext, Verdict, default_stages, first_universe_time

STAGES = ("parse", "dedupe", "backtest", "sanity", "dev", "validation")


class NotEnoughHistory(Exception):
    pass


def until(panel: Any, last_time: int) -> Any:
    """Panel obcięty do wierszy z times <= last_time (ten sam typ, kopie widoków)."""
    stop = int(np.searchsorted(panel.times, last_time, side="right"))
    return type(panel)(times=panel.times[:stop], symbols=panel.symbols,
                       fields={k: v[:stop] for k, v in panel.fields.items()}, universe=panel.universe[:stop])


def periods_for(panel: Any, settings: ResearchSettings, as_of: Optional[int] = None) -> Periods:
    first = int(panel.times[0])
    as_of = int(panel.times[-1]) + HOUR_MS if as_of is None else as_of
    periods = walk_forward(first, as_of, settings.validation_days, settings.holdout_days)
    if periods.dev.end <= first:
        raise NotEnoughHistory("not enough history for the DEV period")
    return periods


def offline_context(panel: Any, settings: ResearchSettings, as_of: Optional[int] = None) -> SieveContext:
    periods = periods_for(panel, settings, as_of)
    inputs = until(panel, periods.holdout.start - HOUR_MS)          # ostatnia świeca przed HOLDOUT
    return SieveContext(inputs=inputs, periods=periods, settings=settings.backtest,
                        thresholds=settings.thresholds, data_start=first_universe_time(inputs))


@dataclass
class Evaluated:
    name: str
    candidate: Candidate
    verdict: Verdict


def evaluate_all(named: Sequence[Tuple[str, str]], ctx: SieveContext, dedupe: bool = True) -> List[Evaluated]:
    """(nazwa, wzór) przez pełne sito; bez dedupe dla baseline'ów (jak ResearchService)."""
    stages = default_stages(ctx.thresholds)
    if not dedupe:
        stages = [s for s in stages if not isinstance(s, DedupeStage)]
    sieve = Sieve(stages)
    out = []
    for name, formula in named:
        c = Candidate(formula=formula, hypothesis=name)
        out.append(Evaluated(name, c, sieve.evaluate(c, ctx)))
    return out


def batch_deflated_sharpe(results: Sequence[Evaluated], ctx: SieveContext) -> int:
    """Deflated Sharpe wszystkich wzorów przebiegu od nowa, z jednego wspólnego zbioru prób: różne
    fingerprinty ocenione w tym kontekście (cała paczka) + ctx.history. Sito liczy DSR w trakcie, więc
    pierwszy wzór widziałby tylko siebie, a ostatni całą paczkę - wynik zależałby od kolejności wejścia.
    Werdykty się nie zmieniają (progi sita nie używają DSR). Zwraca N prób."""
    srs = np.asarray([v for v in ctx.ledger.values() if v is not None], dtype=float)
    trials = (len(set(ctx.ledger) | ctx.history), float(srs.var(ddof=1)) if len(srs) > 1 else 0.0)
    H = ctx.settings.rebalance_hours
    for r in results:
        c = r.candidate
        dev = c.metrics.get("dev")
        if c.result is None or not dev or "start" not in dev:
            continue
        c.metrics["dev"] = with_deflated_sharpe(dev, c.result.between(dev["start"], dev["end"], H), trials)
    return trials[0]


def stage_counts(results: Sequence[Evaluated]) -> Dict[str, int]:
    """Na którym etapie odpadli kandydaci (+ 'validated')."""
    counts = {s: 0 for s in STAGES}
    counts["validated"] = 0
    for r in results:
        counts["validated" if r.verdict.outcome == "validated" else r.verdict.stage] += 1
    return counts
