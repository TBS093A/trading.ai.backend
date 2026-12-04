"""Adapter LLMClient dla OpenAI (Chat Completions + response_format json_schema, strict)."""

import json
from typing import Any, Dict, Optional, Tuple

from ..domain import GeneratorError, LLMResult
from ..llm import cost_usd


class OpenAIStructuredClient:
    provider = "openai"

    def __init__(self, api_key: Optional[str], model: str, prices: Tuple[float, float], max_tokens: int,
                 client: Any = None):
        if client is None:
            if not api_key:
                raise GeneratorError("OPENAI_API_KEY is not set")
            from openai import AsyncOpenAI
            client = AsyncOpenAI(api_key=api_key)
        self.client, self.model, self.prices, self.max_tokens = client, model, prices, max_tokens

    async def complete_structured(self, system: str, prompt: str, schema: Dict[str, Any], name: str) -> LLMResult:
        response = await self.client.chat.completions.create(
            model=self.model,
            max_tokens=self.max_tokens,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            response_format={"type": "json_schema", "json_schema": {"name": name, "schema": schema, "strict": True}},
        )
        usage = response.usage
        input_tokens, output_tokens = int(usage.prompt_tokens), int(usage.completion_tokens)
        result = LLMResult(data={}, provider=self.provider, model=self.model, input_tokens=input_tokens,
                           output_tokens=output_tokens, cost_usd=cost_usd(input_tokens, output_tokens, self.prices))
        message = response.choices[0].message
        if getattr(message, "refusal", None):
            raise GeneratorError(f"model refused: {message.refusal}", result)
        if response.choices[0].finish_reason == "length":
            raise GeneratorError("response truncated (max_tokens)", result)
        try:
            data = json.loads(message.content or "")
        except json.JSONDecodeError as e:
            raise GeneratorError(f"response is not valid JSON: {e}", result)
        return LLMResult(**{**result.__dict__, "data": data})
