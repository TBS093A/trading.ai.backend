"""
registry - rejestr wzorów i ich cykl życia (validated -> paper -> live -> retired), historia zdarzeń,
genealogia (parent_hash), polityka slotów, transactional outbox. Publiczne API modułu (fasada).
"""

from .domain import (ACTIVE, EXPIRED, LIVE, PAPER, REJECTED, RETIRED, STATUSES, TRANSITIONS, VALIDATED, Formula,
                     RegistryError, RegistrySettings, TransitionError, check_transition)
from .service import RegistryService
from .slots import SlotDecision, SlotPolicy

__all__ = [
    "ACTIVE", "EXPIRED", "LIVE", "PAPER", "REJECTED", "RETIRED", "STATUSES", "TRANSITIONS", "VALIDATED", "Formula",
    "RegistryError", "RegistrySettings", "TransitionError", "check_transition", "RegistryService",
    "SlotDecision", "SlotPolicy",
]
