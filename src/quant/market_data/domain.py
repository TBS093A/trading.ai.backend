"""Typy domenowe danych rynkowych (value objects) - bez I/O i bez formatu Binance."""

from dataclasses import dataclass
from typing import Optional

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS

# Kontrakty, których baza to stablecoin albo waluta fiat - zerowa zmienność względem USDT,
# nic nie wnoszą do rankingu przekrojowego.
STABLE_BASES = frozenset({
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USDE", "PYUSD", "USD1", "RLUSD", "EUR", "EURI",
})


@dataclass(frozen=True)
class Contract:
    symbol: str                    # np. BTCUSDT
    base: str
    quote: str
    status: str                    # TRADING | SETTLING | CLOSE | PENDING_TRADING ...
    onboard_date: Optional[int]    # ms UTC


@dataclass(frozen=True)
class Bar:
    """Zamknięta świeca 1h; open_time to początek godziny (ms UTC)."""
    symbol: str
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    quote_volume: float
    trades: int
    taker_buy_quote_volume: float


@dataclass(frozen=True)
class FundingRate:
    symbol: str
    funding_time: int              # chwila rozliczenia (ms UTC); stawka znana od tej chwili
    rate: float


@dataclass(frozen=True)
class UniverseMember:
    """Członek uniwersum ważny od snapshot_time do następnego snapshotu."""
    snapshot_time: int
    symbol: str
    rank: int                      # 1 = największy wolumen
    quote_volume: float            # suma wolumenu USDT w oknie przed snapshotem


class MarketDataError(Exception):
    """Błąd źródła danych (HTTP, format odpowiedzi)."""


class RateLimited(MarketDataError):
    """Giełda ogranicza zapytania (HTTP 429 / 418) - przebieg trzeba przerwać, następny dokończy."""


def last_closed_open_time(now_ms: int) -> int:
    """open_time ostatniej ZAMKNIĘTEJ świecy 1h w chwili now_ms."""
    return (now_ms // HOUR_MS) * HOUR_MS - HOUR_MS
