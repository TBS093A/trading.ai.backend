"""
Port LLM-a (Adapter, sekcja 20.5): generator nie zna SDK dostawcy, tylko complete_structured().
BudgetGuard (Decorator) pilnuje dziennego limitu kosztu przed każdym wywołaniem.
"""

from typing import Any, Awaitable, Callable, Dict, Protocol

from .domain import BudgetExceeded, LLMResult


class LLMClient(Protocol):
    provider: str
    model: str

    async def complete_structured(self, system: str, prompt: str, schema: Dict[str, Any], name: str) -> LLMResult:
        """Jedno wywołanie; odpowiedź zgodna ze schematem (structured output). Błąd sieci ponawia SDK,
        aplikacja nie powtarza wywołań „aż wyjdzie dobry wzór”."""
        ...


def cost_usd(input_tokens: int, output_tokens: int, prices) -> float:
    price_in, price_out = prices
    return round((input_tokens * price_in + output_tokens * price_out) / 1_000_000, 6)


class BudgetGuard:
    """Odmawia wywołania, gdy dzisiejszy koszt (z quant_generation_runs) osiągnął limit."""

    def __init__(self, client: LLMClient, daily_limit_usd: float, spent_today: Callable[[], Awaitable[float]]):
        self.client = client
        self.daily_limit_usd = daily_limit_usd
        self.spent_today = spent_today
        self.provider, self.model = client.provider, client.model

    async def complete_structured(self, system: str, prompt: str, schema: Dict[str, Any], name: str) -> LLMResult:
        spent = await self.spent_today()
        if spent >= self.daily_limit_usd:
            raise BudgetExceeded(f"daily LLM budget used: ${spent:.4f} of ${self.daily_limit_usd:.2f}")
        return await self.client.complete_structured(system, prompt, schema, name)
