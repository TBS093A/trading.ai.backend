"""Composition root modułów quant - jedyne miejsce, które składa serwisy z adapterów.

Taski Celery i kontrolery REST biorą serwisy stąd. Po podziale na mikroserwisy każdy serwis dostanie
własny odpowiednik tego pliku.
"""

from typing import Optional

from .market_data import MarketDataService, MarketDataSettings
from .market_data.adapters.binance_fapi import BinanceFapiClient, Transport


def market_data_service(db, settings: Optional[MarketDataSettings] = None,
                        transport: Optional[Transport] = None) -> MarketDataService:
    settings = settings or MarketDataSettings.from_env()
    return MarketDataService(
        client=BinanceFapiClient(settings.base_url, transport),
        repo=db.get_factory().get_quant_market_data_table(),
        settings=settings,
    )
