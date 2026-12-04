"""Ustawienia generatora LLM (zmienne środowiskowe QUANT_LLM_*; wszystkie mają wartości domyślne)."""

import os
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

DEFAULT_MODELS = {"openai": "gpt-4o", "anthropic": "claude-opus-5-5"}

# USD za 1M tokenów (wejście, wyjście). Inny model = ceny z QUANT_LLM_PRICE_INPUT / _OUTPUT.
PRICES = {
    "gpt-4o": (2.50, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}

# Data odcięcia wiedzy modelu (YYYY-MM-DD) - zapisywana w przebiegu; wynik sprzed niej to tylko sanity check.
KNOWLEDGE_CUTOFFS = {"gpt-4o": "2023-10-01", "claude-opus-5-5": "2026-06-01"}


@dataclass(frozen=True)
class GeneratorSettings:
    provider: str = "openai"               # openai | anthropic
    model: str = DEFAULT_MODELS["openai"]
    proposals: int = 12                    # propozycji na przebieg (projekt: 8-20)
    daily_budget_usd: float = 2.0          # twardy limit kosztu LLM-a na dobę UTC
    max_output_tokens: int = 16000
    recent_trials: int = 30                # ostatnie próby w kontekście
    effort: str = "medium"                 # Anthropic: output_config.effort
    random_control: bool = True            # tyle samo wzorów losowych w tym samym cyklu (grupa kontrolna)
    price_input: Optional[float] = None
    price_output: Optional[float] = None
    knowledge_cutoff: Optional[str] = None

    @property
    def prices(self) -> Tuple[float, float]:
        if self.price_input is not None and self.price_output is not None:
            return self.price_input, self.price_output
        if self.model not in PRICES:
            raise ValueError(f"no price for model {self.model} - set QUANT_LLM_PRICE_INPUT and _OUTPUT")
        return PRICES[self.model]

    @property
    def cutoff(self) -> Optional[str]:
        return self.knowledge_cutoff or KNOWLEDGE_CUTOFFS.get(self.model)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "GeneratorSettings":
        env = os.environ if env is None else env
        d = cls()

        def num(name: str, default, kind):
            raw = env.get(name)
            return kind(raw) if raw not in (None, "") else default

        provider = (env.get("QUANT_LLM_PROVIDER") or d.provider).lower()
        if provider not in DEFAULT_MODELS:
            raise ValueError(f"QUANT_LLM_PROVIDER must be one of {sorted(DEFAULT_MODELS)}")
        return cls(
            provider=provider,
            model=env.get("QUANT_LLM_MODEL") or DEFAULT_MODELS[provider],
            proposals=num("QUANT_LLM_PROPOSALS", d.proposals, int),
            daily_budget_usd=num("QUANT_LLM_DAILY_BUDGET_USD", d.daily_budget_usd, float),
            effort=env.get("QUANT_LLM_EFFORT") or d.effort,
            random_control=(env.get("QUANT_LLM_RANDOM_CONTROL", "true").lower() != "false"),
            price_input=num("QUANT_LLM_PRICE_INPUT", None, float),
            price_output=num("QUANT_LLM_PRICE_OUTPUT", None, float),
            knowledge_cutoff=env.get("QUANT_LLM_KNOWLEDGE_CUTOFF") or None,
        )
