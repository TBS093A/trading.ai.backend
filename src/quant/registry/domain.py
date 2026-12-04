"""
Cykl życia wzoru (sekcja 9 projektu) - maszyna stanów jako tablica przejść z guardami (sekcja 20.6).

    (sito) ──▶ validated ──HOLDOUT, DSR, korelacja, slot──▶ paper ──60 dni + admin──▶ live
       │           │                                          │                        │
       ▼           ├──▶ rejected (HOLDOUT / DSR)               ▼                        ▼
    rejected       └──▶ expired (bez slotu przez 14 dni)    retired                  retired

Wzór jest niemutowalny: tekst, fingerprint i hipoteza nie zmieniają się nigdy; „poprawka” to nowy wzór
z parent_hash. Zmienia się tylko status (projekcja) - historia jest w quant_formula_events.
"""

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

DAY_MS = 24 * 3_600_000

VALIDATED, REJECTED, EXPIRED, PAPER, LIVE, RETIRED = "validated", "rejected", "expired", "paper", "live", "retired"
STATUSES = (VALIDATED, REJECTED, EXPIRED, PAPER, LIVE, RETIRED)
ACTIVE = (PAPER, LIVE)


class RegistryError(Exception):
    pass


class TransitionError(RegistryError):
    pass


@dataclass
class Formula:
    id: int
    formula_hash: str
    formula: str
    canonical: str
    status: str
    generator: str
    created_at: int
    status_changed_at: int
    hypothesis: Optional[str] = None
    family: Optional[str] = None
    parent_hash: Optional[str] = None
    generation_run_id: Optional[int] = None
    last_trial_id: Optional[int] = None
    score: Optional[float] = None                 # DEV sharpe_net z ostatniej oceny (porównanie przy slotach)
    metrics: Dict[str, Any] = field(default_factory=dict)
    holdout_checked_at: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class RegistrySettings:
    paper_slots: int = 5
    live_slots: int = 5
    swap_margin: float = 0.3            # nowy wypiera najsłabszego, gdy lepszy o >= 0.3 Sharpe'a (DEV)
    swap_cooldown_days: int = 7         # maks. jedna podmiana na tydzień
    validated_ttl_days: int = 14        # validated bez slotu -> expired
    min_paper_days: int = 60            # paper -> live najwcześniej po 60 dniach (sekcja 19: 30 -> 60)
    holdout_min_sharpe: float = 0.0
    min_deflated_sharpe: float = 0.95
    max_corr_active: float = 0.7
    promotions_per_pass: int = 1        # jeden nowy wzór na dobę: korelacja liczona względem aktualnych aktywnych

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "RegistrySettings":
        env = os.environ if env is None else env
        raw = env.get("QUANT_MIN_PAPER_DAYS")
        return cls(min_paper_days=int(raw)) if raw not in (None, "") else cls()


Guard = Callable[[Formula, int, RegistrySettings], List[str]]


def _min_paper_days(f: Formula, now_ms: int, s: RegistrySettings) -> List[str]:
    days = (now_ms - f.status_changed_at) / DAY_MS
    return [] if days >= s.min_paper_days else [f"only {days:.1f} days in paper, {s.min_paper_days} required"]


# (z, do) -> guard (None = bez dodatkowych warunków; decyzja zapada w serwisie, np. bramka HOLDOUT)
TRANSITIONS: Dict[Tuple[str, str], Optional[Guard]] = {
    (VALIDATED, PAPER): None,
    (VALIDATED, REJECTED): None,
    (VALIDATED, EXPIRED): None,
    (REJECTED, VALIDATED): None,        # ponowna ocena na nowszych danych przeszła sito
    (EXPIRED, VALIDATED): None,
    (PAPER, LIVE): _min_paper_days,
    (PAPER, RETIRED): None,
    (LIVE, RETIRED): None,
}

# zdarzenia publikowane w outboxie (odbiorcy: execution / portfolio od F4)
OUTBOX_TOPICS = {PAPER: "formula.promoted", LIVE: "formula.promoted", RETIRED: "formula.retired"}


def check_transition(f: Formula, to_status: str, now_ms: int, settings: RegistrySettings) -> None:
    key = (f.status, to_status)
    if key not in TRANSITIONS:
        raise TransitionError(f"transition {f.status} -> {to_status} is not allowed")
    guard = TRANSITIONS[key]
    failures = guard(f, now_ms, settings) if guard else []
    if failures:
        raise TransitionError("; ".join(failures))
