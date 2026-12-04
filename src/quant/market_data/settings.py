"""Ustawienia modułu market_data (zmienne środowiskowe QUANT_*; wszystkie mają wartości domyślne)."""

import os
from dataclasses import dataclass
from typing import Mapping, Optional


@dataclass(frozen=True)
class MarketDataSettings:
    base_url: str = "https://fapi.binance.com"   # publiczne dane rynkowe; bez kluczy API
    quote: str = "USDT"
    tracked_symbols: int = 60          # ile kontraktów (top wg wolumenu 24h) pobieramy - kandydaci do uniwersum
    universe_size: int = 30            # ile z nich wchodzi do uniwersum w danym miesiącu
    universe_lookback_days: int = 30   # okno wolumenu do rankingu uniwersum
    universe_min_coverage: float = 0.9  # min. odsetek świec w oknie (świeże listingi odpadają)
    backfill_days: int = 1095          # historia pobierana dla nowego kontraktu
    max_requests_per_run: int = 600    # budżet zapytań jednego przebiegu (reszta w kolejnym)
    request_pause_s: float = 0.25      # przerwa między zapytaniami (~1/4 limitu wagi Binance)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "MarketDataSettings":
        env = os.environ if env is None else env
        d = cls()

        def num(name: str, default, kind):
            raw = env.get(name)
            return kind(raw) if raw not in (None, "") else default

        return cls(
            base_url=env.get("QUANT_FAPI_BASE_URL") or d.base_url,
            tracked_symbols=num("QUANT_TRACKED_SYMBOLS", d.tracked_symbols, int),
            universe_size=num("QUANT_UNIVERSE_SIZE", d.universe_size, int),
            backfill_days=num("QUANT_BACKFILL_DAYS", d.backfill_days, int),
            max_requests_per_run=num("QUANT_SYNC_MAX_REQUESTS", d.max_requests_per_run, int),
        )
