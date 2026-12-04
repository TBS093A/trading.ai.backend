"""
Klient REST Binance USDⓈ-M Futures (/fapi) - jedyny w projekcie. Korzystają z niego:

- src/trading/binance_futures.py - adapter giełdy dla silnika setupów i kont wzorów (zlecenia, pozycje),
- src/quant/market_data/adapters/binance_fapi.py - publiczne dane rynkowe (świece, funding, kontrakty).

Podpis HMAC-SHA256 dla endpointów prywatnych; klient publiczny (BinanceFuturesClient.public) nie ma kluczy
i odmawia podpisanych wywołań. Transport HTTP wstrzykiwany - w testach atrapa giełdy, bez sieci.
Klucz i sekret nie trafiają do logów, wyjątków ani repr - w błędach jest tylko metoda, ścieżka i kod Binance.
"""

import asyncio
import hashlib
import hmac
import os
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple
from urllib.parse import urlencode

BASE_URLS = {
    "binance_futures_testnet": "https://testnet.binancefuture.com",
    "binance_futures": "https://fapi.binance.com",
}
# Zmienne środowiskowe z kluczem trade-only (SealedSecret w cloud.config).
CREDENTIAL_ENV = {
    "binance_futures_testnet": ("BINANCE_FUTURES_TESTNET_API_KEY", "BINANCE_FUTURES_TESTNET_API_SECRET"),
    "binance_futures": ("BINANCE_FUTURES_API_KEY", "BINANCE_FUTURES_API_SECRET"),
}
RATE_LIMIT_STATUSES = {418, 429}
TIME_CODE = -1021                  # znacznik czasu poza recvWindow

Transport = Callable[[str, str, Dict[str, str]], Awaitable[Tuple[int, Any]]]


class BinanceError(Exception):
    """Giełda odpowiedziała błędem (zlecenie na pewno nie zostało przyjęte w tym wywołaniu)."""

    def __init__(self, status: int, code: Optional[int], msg: str, method: str, path: str):
        self.status, self.code, self.msg = status, code, msg
        super().__init__(f"Binance {method} {path}: HTTP {status}, kod {code}: {msg}")

    @property
    def rate_limited(self) -> bool:
        return self.status in RATE_LIMIT_STATUSES


def requests_transport(timeout: float = 10.0) -> Transport:
    """Domyślny transport: requests w wątku (silnik jest asynchroniczny, requests jest już w zależnościach)."""
    import requests

    session = requests.Session()

    def call(method: str, url: str, headers: Dict[str, str]) -> Tuple[int, Any]:
        response = session.request(method, url, headers=headers, timeout=timeout)
        try:
            body = response.json()
        except ValueError:
            body = {"code": None, "msg": response.text[:200]}
        return response.status_code, body

    async def transport(method: str, url: str, headers: Dict[str, str]) -> Tuple[int, Any]:
        return await asyncio.to_thread(call, method, url, headers)

    return transport


class BinanceFuturesClient:
    """Klient REST /fapi. Sekret tylko w atrybucie prywatnym, nigdy w logach ani wyjątkach."""

    def __init__(self, api_key: str, api_secret: str, base_url: str, transport: Optional[Transport] = None,
                 recv_window: int = 10_000, clock: Callable[[], float] = time.time):
        if not api_key or not api_secret:
            raise ValueError("Binance Futures: brak klucza API lub sekretu")
        self.__api_key = api_key
        self.__api_secret = api_secret.encode()
        self.base_url = base_url.rstrip("/")
        self.transport = transport or requests_transport()
        self.recv_window = recv_window
        self.clock = clock
        self.time_offset_ms = 0

    @classmethod
    def public(cls, base_url: str, transport: Optional[Transport] = None) -> "BinanceFuturesClient":
        """Klient tylko do endpointów publicznych (dane rynkowe) - bez kluczy API."""
        client = cls.__new__(cls)
        client.__api_key = None
        client.__api_secret = None
        client.base_url = base_url.rstrip("/")
        client.transport = transport or requests_transport(timeout=15.0)
        client.recv_window = 0
        client.clock = time.time
        client.time_offset_ms = 0
        return client

    def __repr__(self) -> str:
        key = "***" if self.__api_key else None
        return f"BinanceFuturesClient(base_url={self.base_url!r}, api_key={key})"

    def _sign(self, query: str) -> str:
        return hmac.new(self.__api_secret, query.encode(), hashlib.sha256).hexdigest()

    async def request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None,
                      signed: bool = True, _retry_time: bool = True) -> Any:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {}
        if signed:
            if not self.__api_key:
                raise ValueError(f"Binance {method} {path}: klient publiczny nie podpisuje zapytań")
            params["recvWindow"] = self.recv_window
            params["timestamp"] = int(self.clock() * 1000) + self.time_offset_ms
            query = urlencode(params)
            query += "&signature=" + self._sign(query)
            headers["X-MBX-APIKEY"] = self.__api_key
        else:
            query = urlencode(params)
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        status, body = await self.transport(method, url, headers)
        if status >= 400 or (isinstance(body, dict) and isinstance(body.get("code"), int) and body["code"] < 0):
            code = body.get("code") if isinstance(body, dict) else None
            msg = str(body.get("msg") if isinstance(body, dict) else body)[:300]
            if code == TIME_CODE and signed and _retry_time:
                await self.sync_time()
                params.pop("timestamp", None)
                params.pop("recvWindow", None)
                return await self.request(method, path, params, signed, _retry_time=False)
            raise BinanceError(status, code, msg, method, path)
        return body

    async def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """Publiczny GET (bez podpisu)."""
        return await self.request("GET", path, params, signed=False)

    async def sync_time(self) -> None:
        body = await self.get("/fapi/v1/time")
        self.time_offset_ms = int(body["serverTime"]) - int(self.clock() * 1000)


def credentials_configured(exchange: str) -> bool:
    names = CREDENTIAL_ENV.get(exchange)
    return bool(names and os.getenv(names[0]) and os.getenv(names[1]))


def client_from_env(exchange: str, transport: Optional[Transport] = None) -> BinanceFuturesClient:
    """Podpisany klient dla giełdy z BASE_URLS z kluczem ze zmiennych środowiskowych (CREDENTIAL_ENV)."""
    if exchange not in BASE_URLS:
        raise ValueError(f"nieznana giełda: {exchange}")
    key_env, secret_env = CREDENTIAL_ENV[exchange]
    if not credentials_configured(exchange):
        raise RuntimeError(f"{exchange}: brak {key_env} / {secret_env} w środowisku")
    return BinanceFuturesClient(os.environ[key_env], os.environ[secret_env], BASE_URLS[exchange], transport)
