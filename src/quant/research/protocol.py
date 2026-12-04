"""
Protokół oceny (sekcja 7 projektu): podział czasu i progi akceptacji jako Specification.

   DEV (selekcja, informacja zwrotna dla LLM-a) | VALIDATION (tylko pass/fail) | HOLDOUT (przy promocji, F3)
   ----------------------------------------------+----------------------------+----------------------> as_of
                                         as_of-180d                   as_of-60d

Sito w F2 nie ładuje danych HOLDOUT wcale - nie da się go podejrzeć przy selekcji.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Sequence

DAY_MS = 24 * 3_600_000


@dataclass(frozen=True)
class Period:
    name: str
    start: int
    end: int             # wyłącznie

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "start": self.start, "end": self.end}


@dataclass(frozen=True)
class Periods:
    dev: Period
    validation: Period
    holdout: Period


def walk_forward(start: int, as_of: int, validation_days: int = 120, holdout_days: int = 90) -> Periods:
    holdout_start = as_of - holdout_days * DAY_MS
    validation_start = holdout_start - validation_days * DAY_MS
    return Periods(dev=Period("dev", start, validation_start),
                   validation=Period("validation", validation_start, holdout_start),
                   holdout=Period("holdout", holdout_start, as_of + 1))


# ─────────── Specification ───────────

Metrics = Dict[str, Dict[str, Any]]        # okres -> metryki


class Spec:
    def failures(self, metrics: Metrics) -> List[str]:
        raise NotImplementedError

    def __and__(self, other: "Spec") -> "Spec":
        return AllOf((self, other))


@dataclass(frozen=True)
class AllOf(Spec):
    specs: Sequence[Spec]

    def failures(self, metrics: Metrics) -> List[str]:
        return [f for s in self.specs for f in s.failures(metrics)]


@dataclass(frozen=True)
class MinMetric(Spec):
    period: str
    name: str
    threshold: float

    def failures(self, metrics: Metrics) -> List[str]:
        value = metrics.get(self.period, {}).get(self.name)
        if value is None or value < self.threshold:
            return [f"{self.period} {self.name} = {_fmt(value)} < {self.threshold:g}"]
        return []


@dataclass(frozen=True)
class MaxMetric(Spec):
    period: str
    name: str
    threshold: float

    def failures(self, metrics: Metrics) -> List[str]:
        value = metrics.get(self.period, {}).get(self.name)
        if value is None or value > self.threshold:
            return [f"{self.period} {self.name} = {_fmt(value)} > {self.threshold:g}"]
        return []


@dataclass(frozen=True)
class SameSign(Spec):
    name: str
    first: str
    second: str

    def failures(self, metrics: Metrics) -> List[str]:
        a = metrics.get(self.first, {}).get(self.name)
        b = metrics.get(self.second, {}).get(self.name)
        if a is None or b is None or (a > 0) != (b > 0) or a == 0 or b == 0:
            return [f"{self.name} changes sign between {self.first} ({_fmt(a)}) and {self.second} ({_fmt(b)})"]
        return []


def _fmt(value) -> str:
    return "n/a" if value is None else f"{value:.4g}"


@dataclass(frozen=True)
class Thresholds:
    """Progi z sekcji 7 projektu (do kalibracji). icir per okres rebalansu: 0.1 dziennie ~ 1.9 rocznie."""
    min_coverage: float = 0.8
    max_turnover: float = 0.6
    min_periods: int = 180
    dev_rank_ic: float = 0.02
    dev_icir: float = 0.1
    dev_sharpe: float = 1.0
    validation_sharpe: float = 0.5

    def sanity(self) -> Spec:
        return (MinMetric("dev", "coverage", self.min_coverage) & MaxMetric("dev", "turnover", self.max_turnover)
                & MinMetric("dev", "n_periods", self.min_periods))

    def dev(self) -> Spec:
        return (MinMetric("dev", "rank_ic_mean", self.dev_rank_ic) & MinMetric("dev", "icir", self.dev_icir)
                & MinMetric("dev", "sharpe_net", self.dev_sharpe))

    def validation(self) -> Spec:
        return MinMetric("validation", "sharpe_net", self.validation_sharpe) & SameSign(
            "rank_ic_mean", "dev", "validation")
