"""
Klient Anthropic (Messages API) - structured output przez output_config.format.

- Wymuszony tool_choice na nowych modelach zwraca 400, więc JSON idzie przez output_config.format.
- Na modelach z server-side fallback odmowa klasyfikatora przechodzi na model zastępczy w tym samym
  wywołaniu (fallbacks="default"); StructuredCompletion.model to model, który faktycznie odpowiedział.
- Thinking adaptacyjny (domyślny), głębokość przez output_config.effort.
"""

from typing import Any, Dict, Optional

from .structured import StructuredCompletion, parse_json

FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5")


class AnthropicAPI:
    def __init__(self, api_key: Optional[str] = None, client: Any = None):
        if client is None:
            import anthropic
            # bez api_key SDK bierze ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / profil `ant auth login`
            client = anthropic.AsyncAnthropic(api_key=api_key) if api_key else anthropic.AsyncAnthropic()
        self.__client = client

    async def complete_structured(self, system: str, prompt: str, schema: Dict[str, Any], name: str,
                                  model: str, max_tokens: int, effort: str = "medium") -> StructuredCompletion:
        kwargs: Dict[str, Any] = {}
        if model in FALLBACK_MODELS:
            kwargs = {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        response = await self.__client.beta.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            **kwargs,
        )
        usage = response.usage
        input_tokens = int(usage.input_tokens or 0) + int(getattr(usage, "cache_creation_input_tokens", 0) or 0) \
            + int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        served_by = getattr(response, "model", None) or model
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            data, error = None, f"model refused ({getattr(details, 'category', None)})"
        elif response.stop_reason == "max_tokens":
            data, error = None, "response truncated (max_tokens)"
        else:
            data, error = parse_json(next((b.text for b in response.content if b.type == "text"), None))
        return StructuredCompletion(data=data, model=served_by, input_tokens=input_tokens,
                                    output_tokens=int(usage.output_tokens or 0), error=error)
