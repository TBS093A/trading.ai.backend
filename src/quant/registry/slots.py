"""Polityka slotów (Strategy, sekcja 20.6): wolny slot albo wypchnięcie najsłabszego z histerezą i limitem
podmian. Wymienna bez ruszania maszyny stanów."""

from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

from .domain import DAY_MS


@dataclass(frozen=True)
class SlotDecision:
    kind: str                         # free | replace | none
    victim_id: Optional[int] = None
    reason: str = ""


class SlotPolicy:
    def __init__(self, slots: int, margin: float, cooldown_days: int):
        self.slots, self.margin, self.cooldown_days = slots, margin, cooldown_days

    def decide(self, score: Optional[float], occupants: Sequence[Tuple[int, Optional[float]]],
               last_swap_at: Optional[int], now_ms: int) -> SlotDecision:
        if len(occupants) < self.slots:
            return SlotDecision("free", reason=f"free slot ({len(occupants)}/{self.slots})")
        if score is None:
            return SlotDecision("none", reason="no score to compare")
        if last_swap_at is not None and now_ms - last_swap_at < self.cooldown_days * DAY_MS:
            return SlotDecision("none", reason=f"slots full, last swap less than {self.cooldown_days} days ago")
        victim_id, victim_score = min(occupants, key=lambda o: (o[1] if o[1] is not None else float("-inf"), o[0]))
        base = victim_score if victim_score is not None else float("-inf")
        if score >= base + self.margin:
            return SlotDecision("replace", victim_id,
                                f"better than the weakest (#{victim_id}) by >= {self.margin:g} Sharpe")
        return SlotDecision("none", reason=f"slots full, not better than the weakest by {self.margin:g} Sharpe")
