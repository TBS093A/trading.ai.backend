"""
Generator wzorów (sekcja 8 projektu): DTO propozycji, schemat odpowiedzi LLM-a i jej walidacja.

LLM dostaje kontekst (spec DSL-a, aktywne wzory, ostatnie próby, skrót reżimu rynku) i zwraca listę propozycji
przez structured output. Wszystko poza schematem jest odrzucane i zapisywane jako próba na etapie 'schema'.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

FAMILIES = ("momentum", "reversal", "volatility", "volume", "funding", "mixed")
MAX_HYPOTHESIS = 500


class GeneratorError(Exception):
    """usage = LLMResult bez danych, gdy odpowiedź przyszła, ale jest nieużywalna (koszt i tak naliczony)."""

    def __init__(self, message: str, usage: Optional["LLMResult"] = None):
        super().__init__(message)
        self.usage = usage


class BudgetExceeded(GeneratorError):
    pass


@dataclass(frozen=True)
class Proposal:
    formula: str
    hypothesis: str
    family: str
    parent_hash: Optional[str] = None


@dataclass(frozen=True)
class LLMResult:
    data: Dict[str, Any]
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float


@dataclass(frozen=True)
class GenerationContext:
    system: str
    prompt: str
    context_hash: str
    known_hashes: Tuple[str, ...] = ()          # fingerprinty pokazane w kontekście (dozwolone parent_hash)
    stats: Dict[str, Any] = field(default_factory=dict)


def proposal_schema(n: int) -> Dict[str, Any]:
    """JSON Schema odpowiedzi (strict: wszystkie pola wymagane, bez dodatkowych)."""
    return {
        "type": "object",
        "properties": {
            "proposals": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "formula": {"type": "string", "description": "formula in the DSL"},
                        "hypothesis": {"type": "string", "description": "1-3 sentences: why it should work"},
                        "family": {"type": "string", "enum": list(FAMILIES)},
                        "parent_hash": {"anyOf": [{"type": "string"}, {"type": "null"}],
                                        "description": "fingerprint of the mutated formula, or null"},
                    },
                    "required": ["formula", "hypothesis", "family", "parent_hash"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["proposals"],
        "additionalProperties": False,
    }


def parse_proposals(data: Any, known_hashes: Tuple[str, ...], limit: int) -> Tuple[List[Proposal], List[str]]:
    """Odpowiedź LLM-a -> (propozycje, błędy schematu). Nadmiarowe propozycje ponad limit są odrzucane."""
    errors: List[str] = []
    items = data.get("proposals") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], ["response has no 'proposals' list"]
    out: List[Proposal] = []
    for i, item in enumerate(items):
        if len(out) >= limit:
            errors.append(f"proposal {i}: over the limit of {limit}")
            continue
        if not isinstance(item, dict):
            errors.append(f"proposal {i}: not an object")
            continue
        formula, hypothesis, family = item.get("formula"), item.get("hypothesis"), item.get("family")
        if not isinstance(formula, str) or not formula.strip():
            errors.append(f"proposal {i}: missing formula")
            continue
        if family not in FAMILIES:
            errors.append(f"proposal {i}: unknown family {family!r}")
            continue
        parent = item.get("parent_hash")
        out.append(Proposal(formula=formula.strip(), hypothesis=str(hypothesis or "")[:MAX_HYPOTHESIS],
                            family=family, parent_hash=parent if parent in known_hashes else None))
    return out, errors
