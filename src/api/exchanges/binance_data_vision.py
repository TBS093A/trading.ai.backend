"""
Klient archiwów Binance Data Vision (data.binance.vision) - publiczne, miesięczne pliki ZIP z historią
USDⓈ-M Futures: świece 1h i stawki fundingu. Bez kluczy i bez limitów wagi /fapi; działa też tam, gdzie
fapi.binance.com jest zablokowane (np. runnery GitHub Actions w USA - HTTP 451).

Używany przez raport nocny quant (src/quant/market_data/adapters/data_vision.py). Pliki trafiają do
katalogu cache (cache_dir/<ścieżka archiwum>) - zamknięty miesiąc się nie zmienia, więc drugi przebieg nie
pobiera nic poza nowym miesiącem. Każdy plik ma sumę SHA-256 (raport zapisuje źródła).

Transport HTTP wstrzykiwany: (url) -> (status, bytes); w testach atrapa, bez sieci.
"""

import csv
import hashlib
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple
from zipfile import BadZipFile, ZipFile

BASE_URL = "https://data.binance.vision/data/futures/um/monthly"
KINDS = {"klines": ("klines/{symbol}/1h", "{symbol}-1h-{month}"),
         "funding": ("fundingRate/{symbol}", "{symbol}-fundingRate-{month}")}
HEADERS = {"klines": "open_time", "funding": "calc_time"}

Transport = Callable[[str], Tuple[int, bytes]]


class DataVisionError(Exception):
    """Archiwum uszkodzone albo serwer odpowiedział błędem innym niż 404."""


def requests_transport(timeout: float = 30.0) -> Transport:
    import requests

    session = requests.Session()

    def get(url: str) -> Tuple[int, bytes]:
        response = session.get(url, timeout=timeout)
        return response.status_code, response.content

    return get


@dataclass(frozen=True)
class Archive:
    url: str
    sha256: str
    rows: List[List[str]]                # wiersze CSV bez nagłówka


class BinanceDataVisionClient:
    def __init__(self, cache_dir: Optional[Path] = None, transport: Optional[Transport] = None,
                 base_url: str = BASE_URL):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.transport = transport or requests_transport()
        self.base_url = base_url.rstrip("/")
        self.downloads = 0                # ile plików pobrano z sieci (reszta z cache)

    def monthly(self, kind: str, symbol: str, month: str) -> Optional[Archive]:
        """Archiwum miesiąca 'YYYY-MM' ('klines' 1h albo 'funding'); None = brak pliku (404 - kontraktu
        jeszcze / już nie było albo miesiąc nie jest opublikowany)."""
        directory, stem = (p.format(symbol=symbol, month=month) for p in KINDS[kind])
        relative = f"{directory}/{stem}.zip"
        url = f"{self.base_url}/{relative}"
        data = self._cached(relative)
        if data is None:
            status, data = self.transport(url)
            if status == 404:
                return None
            if status != 200:
                raise DataVisionError(f"Data Vision {url}: HTTP {status}")
            self.downloads += 1
            self._store(relative, data)
        try:
            with ZipFile(io.BytesIO(data)) as archive, archive.open(f"{stem}.csv") as member:
                rows = [row for row in csv.reader(io.TextIOWrapper(member, encoding="utf-8-sig")) if row]
        except (BadZipFile, KeyError, UnicodeError, csv.Error) as e:
            if self.cache_dir:
                (self.cache_dir / relative).unlink(missing_ok=True)
            raise DataVisionError(f"Data Vision {url}: invalid archive ({e})") from e
        if rows and rows[0] and rows[0][0] == HEADERS[kind]:
            rows = rows[1:]
        return Archive(url=url, sha256=hashlib.sha256(data).hexdigest(), rows=rows)

    def _cached(self, relative: str) -> Optional[bytes]:
        if self.cache_dir is None:
            return None
        path = self.cache_dir / relative
        return path.read_bytes() if path.is_file() else None

    def _store(self, relative: str, data: bytes) -> None:
        if self.cache_dir is None:
            return
        path = self.cache_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
