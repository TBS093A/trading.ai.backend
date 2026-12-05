"""Porty modułu registry (adaptery: tabele Postgres, research.ResearchService, atrapy w testach)."""

from typing import Any, Collection, Dict, List, Optional, Protocol, Sequence, Tuple

from .domain import Formula


class RegistryRepository(Protocol):
    async def get(self, formula_id: int) -> Optional[Formula]: ...

    async def by_hash(self, formula_hash: str) -> Optional[Formula]: ...

    async def list(self, statuses: Optional[Sequence[str]], limit: int, offset: int) -> List[Formula]: ...

    async def insert(self, formula: Formula, event: Dict[str, Any]) -> int:
        """Nowy wzór + zdarzenie 'registered' w jednej transakcji."""
        ...

    async def update_evaluation(self, formula_id: int, last_trial_id: Optional[int], score: Optional[float],
                                metrics: Dict[str, Any], holdout_checked_at: Optional[int] = None) -> None:
        """Wynik ostatniej oceny (status bez zmian). holdout_checked_at ustawia się tylko raz."""
        ...

    async def transition(self, formula_id: int, from_status: str, to_status: str, event: Dict[str, Any],
                         outbox: Optional[Dict[str, Any]], updates: Optional[Dict[str, Any]] = None) -> bool:
        """Status + zdarzenie + outbox w jednej transakcji; False, gdy status zmienił się w międzyczasie."""
        ...

    async def events(self, formula_id: int) -> List[Dict[str, Any]]: ...

    async def children(self, formula_hash: str) -> List[Formula]: ...

    async def last_event_at(self, kind: str) -> Optional[int]: ...


class PromotionResearch(Protocol):
    engine_version: int                  # bieżąca wersja silnika backtestu (HOLDOUT innej wersji nie wraca)

    async def promotion_metrics(self, candidates: Sequence[Tuple[str, Optional[int]]], actives: Sequence[str],
                                now_ms: int, holdout_for: Optional[Collection[str]] = None
                                ) -> Dict[str, Dict[str, Any]]:
        """Metryki DEV, korelacje z aktywnymi i HOLDOUT. holdout_for = wzory, dla których wolno policzyć
        (i zapisać) HOLDOUT; None = wszystkie. Pozostali dostają tylko DEV i korelacje."""
        ...
