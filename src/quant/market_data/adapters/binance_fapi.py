"""
Adapter publicznych danych Binance USDT-M Futures (/fapi) - anti-corruption layer: listy list i stringi
z Binance zamieniane są tu na Contract / Bar / FundingRate. Poza tym plikiem nikt w quant nie zna formatu Binance.

HTTP, transport i błędy giełdy daje wspólny klient src/api/exchanges/binance_futures.py (tryb publiczny,
bez kluczy API); tu tylko mapowanie odpowiedzi na typy domenowe i BinanceError -> RateLimited / MarketDataError.
"""

from typing import Any, Dict, List, Optional

from ....api.exchanges.binance_futures import BinanceError, BinanceFuturesClient
from ..domain import Bar, Contract, FundingRate, MarketDataError, RateLimited

MAX_KLINES_LIMIT = 1000        # waga 5 (1500 kosztuje 10 za 50% więcej danych)
MAX_FUNDING_LIMIT = 1000


class BinanceFapiClient:
    def __init__(self, client: BinanceFuturesClient):
        self.client = client

    async def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        try:
            return await self.client.get(path, params)
        except BinanceError as e:
            if e.rate_limited:
                raise RateLimited(f"Binance {path}: HTTP {e.status}") from e
            raise MarketDataError(f"Binance {path}: HTTP {e.status}: {e.msg}") from e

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
