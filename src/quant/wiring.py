"""Composition root modułów quant - jedyne miejsce, które składa serwisy z adapterów.

Taski Celery i kontrolery REST biorą serwisy stąd. Po podziale na mikroserwisy każdy serwis dostanie
własny odpowiednik tego pliku.
"""

from typing import Optional

from .market_data import MarketDataService, MarketDataSettings
from .market_data.adapters.binance_fapi import BinanceFapiClient, Transport
from .registry import RegistryService, RegistrySettings
from .research import ResearchService, ResearchSettings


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
