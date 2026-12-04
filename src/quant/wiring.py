"""Composition root modułów quant - jedyne miejsce, które składa serwisy z adapterów.

Taski Celery i kontrolery REST biorą serwisy stąd. Po podziale na mikroserwisy każdy serwis dostanie
własny odpowiednik tego pliku.
"""

import os
import time
from typing import Optional

from .generator import BudgetGuard, GeneratorService, GeneratorSettings
from .market_data import MarketDataService, MarketDataSettings
from .market_data.adapters.binance_fapi import BinanceFapiClient, Transport
from .registry import RegistryService, RegistrySettings
from .research import ResearchService, ResearchSettings

DAY_MS = 24 * 3_600_000


def market_data_service(db, settings: Optional[MarketDataSettings] = None,
                        transport: Optional[Transport] = None) -> MarketDataService:
    settings = settings or MarketDataSettings.from_env()
    return MarketDataService(
        client=BinanceFapiClient(settings.base_url, transport),
        repo=db.get_factory().get_quant_market_data_table(),
        settings=settings,
    )


def research_service(db, settings: Optional[ResearchSettings] = None) -> ResearchService:
    """Research czyta panel przez fasadę market_data (po podziale: klient HTTP serwisu market-data),
    a werdykty sita oddaje do rejestru (oba moduły trafią do jednego serwisu alpha-research)."""
    return _alpha_research(db, settings)[0]


def registry_service(db, settings: Optional[ResearchSettings] = None) -> RegistryService:
    return _alpha_research(db, settings)[1]


def llm_client(settings: GeneratorSettings, spent_today) -> BudgetGuard:
    """Dostawca z QUANT_LLM_PROVIDER (domyślnie openai), za dziennym limitem kosztu."""
    if settings.provider == "anthropic":
        from .generator.adapters.anthropic_client import AnthropicStructuredClient
        client = AnthropicStructuredClient(os.getenv("ANTHROPIC_API_KEY"), settings.model, settings.prices,
                                           settings.max_output_tokens, settings.effort)
    else:
        from .generator.adapters.openai_client import OpenAIStructuredClient
        client = OpenAIStructuredClient(os.getenv("OPENAI_API_KEY"), settings.model, settings.prices,
                                        settings.max_output_tokens)
    return BudgetGuard(client, settings.daily_budget_usd, spent_today)


def generator_service(db, with_llm: bool = True,
                      settings: Optional[GeneratorSettings] = None) -> GeneratorService:
    research, registry = _alpha_research(db)
    settings = settings or GeneratorSettings.from_env()

    async def spent_today() -> float:
        now = int(time.time() * 1000)
        return await research.repo.llm_cost_since(now - now % DAY_MS)

    llm = llm_client(settings, spent_today) if with_llm else None
    return GeneratorService(llm, research, registry.repo, settings)


def _alpha_research(db, settings: Optional[ResearchSettings] = None):
    factory = db.get_factory()
    registry = RegistryService(repo=factory.get_quant_registry_table(), research=None,
                               settings=RegistrySettings())
    research = ResearchService(
        panels=market_data_service(db),
        repo=factory.get_quant_research_table(),
        settings=settings or ResearchSettings.from_env(),
        sink=registry,
    )
    registry.research = research
    return research, registry
