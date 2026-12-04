"""
Adapter publicznych danych Binance USDT-M Futures (/fapi) - anti-corruption layer: listy list i stringi
z Binance zamieniane są tu na Contract / Bar / FundingRate. Poza tym plikiem nikt nie zna formatu Binance.

Bez kluczy API (tylko endpointy publiczne). Transport HTTP wstrzykiwany - w testach atrapa, bez sieci.
Celowo nie korzysta z src/trading/binance_futures.py: market_data nie zależy od modułu wykonawczego.
"""

import asyncio
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from ..domain import Bar, Contract, FundingRate, MarketDataError, RateLimited

Transport = Callable[[str], Awaitable[Tuple[int, Any]]]

RATE_LIMIT_STATUSES = {418, 429}
MAX_KLINES_LIMIT = 1000        # waga 5 (1500 kosztuje 10 za 50% więcej danych)
MAX_FUNDING_LIMIT = 1000


def requests_transport(timeout: float = 15.0) -> Transport:
    """GET przez requests w wątku (requests jest już w zależnościach)."""
    import requests

    session = requests.Session()

    def call(url: str) -> Tuple[int, Any]:
        response = session.get(url, timeout=timeout)
        try:
            body = response.json()
        except ValueError:
            body = {"code": None, "msg": response.text[:200]}
        return response.status_code, body

    async def transport(url: str) -> Tuple[int, Any]:
        return await asyncio.to_thread(call, url)

    return transport


class BinanceFapiClient:
    def __init__(self, base_url: str, transport: Optional[Transport] = None):
        self.base_url = base_url.rstrip("/")
        self.transport = transport or requests_transport()

    async def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        query = urlencode({k: v for k, v in (params or {}).items() if v is not None})
        status, body = await self.transport(f"{self.base_url}{path}" + (f"?{query}" if query else ""))
        if status in RATE_LIMIT_STATUSES:
            raise RateLimited(f"Binance {path}: HTTP {status}")
        if status >= 400 or (isinstance(body, dict) and isinstance(body.get("code"), int) and body["code"] < 0):
            msg = str(body.get("msg") if isinstance(body, dict) else body)[:300]
            raise MarketDataError(f"Binance {path}: HTTP {status}: {msg}")
        return body

    async def perpetual_contracts(self, quote: str) -> List[Contract]:
        body = await self._get("/fapi/v1/exchangeInfo")
        out = []
        for s in body.get("symbols", []):
            if s.get("contractType") != "PERPETUAL" or s.get("quoteAsset") != quote:
                continue
            onboard = s.get("onboardDate")
            out.append(Contract(symbol=s["symbol"], base=s["baseAsset"], quote=s["quoteAsset"],
                                status=s.get("status", ""), onboard_date=int(onboard) if onboard else None))
        return out

    async def quote_volumes_24h(self) -> Dict[str, float]:
        body = await self._get("/fapi/v1/ticker/24hr")
        return {t["symbol"]: float(t.get("quoteVolume") or 0.0) for t in body}

    async def klines(self, symbol: str, start: int, end: int, limit: int = MAX_KLINES_LIMIT) -> List[Bar]:
        """Świece 1h z open_time w [start, end]."""
        body = await self._get("/fapi/v1/klines", {
            "symbol": symbol, "interval": "1h", "startTime": start, "endTime": end,
            "limit": min(limit, MAX_KLINES_LIMIT),
        })
        # [open_time, open, high, low, close, volume, close_time, quote_volume, trades,
        #  taker_buy_base_volume, taker_buy_quote_volume, ignore]
        return [
            Bar(symbol=symbol, open_time=int(k[0]), open=float(k[1]), high=float(k[2]), low=float(k[3]),
                close=float(k[4]), volume=float(k[5]), quote_volume=float(k[7]), trades=int(k[8]),
                taker_buy_quote_volume=float(k[10]))
            for k in body if start <= int(k[0]) <= end
        ]

    async def funding_rates(self, symbol: str, start: int, end: int,
                            limit: int = MAX_FUNDING_LIMIT) -> List[FundingRate]:
        body = await self._get("/fapi/v1/fundingRate", {
            "symbol": symbol, "startTime": start, "endTime": end, "limit": min(limit, MAX_FUNDING_LIMIT),
        })
        return [FundingRate(symbol=symbol, funding_time=int(f["fundingTime"]), rate=float(f["fundingRate"]))
                for f in body if start <= int(f["fundingTime"]) <= end]
