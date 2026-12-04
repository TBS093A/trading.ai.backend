"""
Adapter portu LLMClient nad klientami z src/api/llms (OpenaiAPI, AnthropicAPI) - jeden dla obu dostawców.

Klient API robi wywołanie i zwraca StructuredCompletion; tu tylko tłumaczenie na język generatora:
LLMResult z kosztem (cennik modelu, który faktycznie odpowiedział) i GeneratorError z usage przy odmowie,
ucięciu albo złym JSON-ie - koszt nieudanego wywołania też trafia do dziennego budżetu.
"""

from typing import Any, Dict, Tuple

from ..domain import GeneratorError, LLMResult
from ..llm import cost_usd
from ..settings import PRICES


class StructuredLLM:
    def __init__(self, api: Any, provider: str, model: str, prices: Tuple[float, float], max_tokens: int,
                 **options: Any):
        self.api, self.provider, self.model = api, provider, model
        self.prices, self.max_tokens, self.options = prices, max_tokens, options

    async def complete_structured(self, system: str, prompt: str, schema: Dict[str, Any], name: str) -> LLMResult:
        out = await self.api.complete_structured(system, prompt, schema, name, model=self.model,
                                                 max_tokens=self.max_tokens, **self.options)
        # cennik z ustawień (może być nadpisany env); model zastępczy - jego cennik z PRICES
        prices = self.prices if out.model == self.model else PRICES.get(out.model, self.prices)
        result = LLMResult(data=out.data or {}, provider=self.provider, model=out.model,
                           input_tokens=out.input_tokens, output_tokens=out.output_tokens,
                           cost_usd=cost_usd(out.input_tokens, out.output_tokens, prices))
        if out.error:
            raise GeneratorError(out.error, result)
        return result
