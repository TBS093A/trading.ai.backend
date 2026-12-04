"""Wspólny wynik structured output (JSON zgodny ze schematem) dla klientów LLM z src/api/llms."""

from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class StructuredCompletion:
    """Odpowiedź jednego wywołania. Usage jest zawsze wypełnione (także przy odmowie / ucięciu), żeby
    wywołujący mógł policzyć koszt; error != None oznacza, że data nie nadaje się do użycia."""
    data: Optional[Dict[str, Any]]
    model: str                    # model, który faktycznie odpowiedział (może być zastępczy)
    input_tokens: int
    output_tokens: int
    error: Optional[str] = None   # odmowa modelu, ucięcie na max_tokens, niepoprawny JSON


def parse_json(text: Optional[str]):
    """(dane, błąd) - błąd zamiast wyjątku, żeby usage z odpowiedzi nie przepadł."""
    import json
    try:
        return json.loads(text or ""), None
    except json.JSONDecodeError as e:
        return None, f"response is not valid JSON: {e}"
