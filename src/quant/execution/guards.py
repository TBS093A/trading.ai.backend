"""
Guardy rebalansu (Chain of Responsibility, sekcja 11 projektu). Kolejność: kill switch, świeżość danych,
dzienna strata, skok obrotu. Pierwszy 'halt' zatrzymuje rebalans (pozycje zostają, jak były); 'warn'
tylko zapisuje zdarzenie i alert.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from .domain import ExecutionSettings

HOUR_MS = 3_600_000


@dataclass
class GuardContext:
    account: Dict[str, Any]
    settings: ExecutionSettings
    max_turnover: float
    now: int
    latest_bar_time: Optional[int]     # open_time ostatniej świecy z cenami
    coverage: float
    equity: float
    equity_day_ago: Optional[float]
    turnover_wanted: float
    initial: bool                      # pierwsze budowanie portfela (brak pozycji)


@dataclass(frozen=True)
class GuardResult:
    action: str                        # halt | warn
    reason: str
    detail: Dict[str, Any] = field(default_factory=dict)


class Guard:
    def check(self, ctx: GuardContext) -> Optional[GuardResult]:
        raise NotImplementedError


class KillSwitchGuard(Guard):
    def check(self, ctx):
        if ctx.account.get("kill_switch"):
            return GuardResult("halt", "kill_switch", {"kill_reason": ctx.account.get("kill_reason")})
        return None


class StaleDataGuard(Guard):
    def check(self, ctx):
        if ctx.latest_bar_time is None:
            return GuardResult("halt", "stale_data", {"latest_bar_time": None})
        age_h = (ctx.now - (ctx.latest_bar_time + HOUR_MS)) / HOUR_MS
        if age_h > ctx.settings.stale_hours or ctx.coverage < ctx.settings.min_coverage:
            return GuardResult("halt", "stale_data", {"age_hours": round(age_h, 2), "coverage": ctx.coverage})
        return None


class DailyLossGuard(Guard):
    def check(self, ctx):
        if ctx.equity_day_ago and ctx.equity_day_ago > 0:
            change = (ctx.equity - ctx.equity_day_ago) / ctx.equity_day_ago * 100.0
            if change <= -ctx.settings.daily_loss_limit_pct:
                return GuardResult("halt", "daily_loss", {"change_pct": round(change, 3)})
        return None


class TurnoverSpikeGuard(Guard):
    """Chciany obrót > spike * max_turnover: wykonanie i tak jest przycięte do max_turnover (portfolio),
    tu tylko sygnał, że coś się gwałtownie zmieniło (nowy wzór, skok danych)."""

    def check(self, ctx):
        if not ctx.initial and ctx.turnover_wanted > ctx.settings.turnover_spike * ctx.max_turnover:
            return GuardResult("warn", "turnover_spike", {"turnover_wanted": round(ctx.turnover_wanted, 4)})
        return None


DEFAULT_GUARDS: Sequence[Guard] = (KillSwitchGuard(), StaleDataGuard(), DailyLossGuard(), TurnoverSpikeGuard())


def run_guards(ctx: GuardContext, guards: Sequence[Guard] = DEFAULT_GUARDS) -> List[GuardResult]:
    """Wyniki do pierwszego 'halt' włącznie."""
    out = []
    for guard in guards:
        result = guard.check(ctx)
        if result is not None:
            out.append(result)
            if result.action == "halt":
                break
    return out
