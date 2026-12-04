"""
generator - propozycje wzorów od LLM-a (OpenAI albo Anthropic za wspólnym portem), kontekst promptu,
dzienny limit kosztu, grupa kontrolna z generatora losowego. Publiczne API modułu (fasada).
"""

from .context import SYSTEM, PromptContextBuilder, market_summary
from .domain import (FAMILIES, BudgetExceeded, GenerationContext, GeneratorError, LLMResult, Proposal,
                     parse_proposals, proposal_schema)
from .llm import BudgetGuard, LLMClient, cost_usd
from .service import GeneratorService
from .settings import GeneratorSettings

__all__ = [
    "SYSTEM", "PromptContextBuilder", "market_summary", "FAMILIES", "BudgetExceeded", "GenerationContext",
    "GeneratorError", "LLMResult", "Proposal", "parse_proposals", "proposal_schema", "BudgetGuard", "LLMClient",
    "cost_usd", "GeneratorService", "GeneratorSettings",
]
