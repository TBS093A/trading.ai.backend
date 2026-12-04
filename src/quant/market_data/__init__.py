"""
market_data - świece 1h i funding z Binance USDT-M Futures, katalog kontraktów, uniwersum w czasie,
panel T x N. Publiczne API modułu (fasada) - inne moduły importują tylko stąd.
"""

from .domain import (HOUR_MS, Bar, Contract, FundingRate, MarketDataError, RateLimited, UniverseMember,
                     last_closed_open_time)
from .panel import BAR_FIELDS, Panel, build_panel, settlement_rates
from .service import MarketDataService, SyncReport
from .settings import MarketDataSettings

__all__ = [
    "HOUR_MS", "Bar", "Contract", "FundingRate", "MarketDataError", "RateLimited", "UniverseMember",
    "last_closed_open_time", "BAR_FIELDS", "Panel", "build_panel", "settlement_rates", "MarketDataService", "SyncReport",
    "MarketDataSettings",
]
