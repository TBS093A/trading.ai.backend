"""
Adapter LLMClient dla Anthropic (Messages API, structured output przez output_config.format).

- Wymuszony tool_choice na nowych modelach zwraca 400, więc JSON idzie przez output_config.format.
- Na modelach z server-side fallback odmowa klasyfikatora przechodzi na model zastępczy w tym samym
  wywołaniu (fallbacks="default"); koszt liczony według modelu, który faktycznie odpowiedział.
- Thinking adaptacyjny (domyślny), głębokość przez output_config.effort.
"""

import json
from typing import Any, Dict, Optional, Tuple

from ..domain import GeneratorError, LLMResult
from ..llm import cost_usd
from ..settings import PRICES

FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5")


class AnthropicStructuredClient:
    provider = "anthropic"

    def __init__(self, api_key: Optional[str], model: str, prices: Tuple[float, float], max_tokens: int,
                 effort: str = "medium", client: Any = None):
        if client is None:
            import anthropic
            # bez api_key SDK bierze ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / profil `ant auth login`
            client = anthropic.AsyncAnthropic(api_key=api_key) if api_key else anthropic.AsyncAnthropic()
        self.client, self.model, self.prices = client, model, prices
        self.max_tokens, self.effort = max_tokens, effort

    async def complete_structured(self, system: str, prompt: str, schema: Dict[str, Any], name: str) -> LLMResult:
        kwargs: Dict[str, Any] = {}
        if self.model in FALLBACK_MODELS:
            kwargs = {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        response = await self.client.beta.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
            **kwargs,
        )
        usage = response.usage
        input_tokens = int(usage.input_tokens or 0) + int(getattr(usage, "cache_creation_input_tokens", 0) or 0) \
            + int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        output_tokens = int(usage.output_tokens or 0)
        served_by = getattr(response, "model", None) or self.model
        result = LLMResult(data={}, provider=self.provider, model=served_by, input_tokens=input_tokens,
                           output_tokens=output_tokens,
                           cost_usd=cost_usd(input_tokens, output_tokens, PRICES.get(served_by, self.prices)))
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            raise GeneratorError(f"model refused ({getattr(details, 'category', None)})", result)
        if response.stop_reason == "max_tokens":
            raise GeneratorError("response truncated (max_tokens)", result)
        text = next((b.text for b in response.content if b.type == "text"), None)
        try:
            data = json.loads(text or "")
        except json.JSONDecodeError as e:
            raise GeneratorError(f"response is not valid JSON: {e}", result)
        return LLMResult(**{**result.__dict__, "data": data})
