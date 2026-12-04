"""
Tabele modułu market_data (repozytorium Postgres). Rejestrowane w DatabasePostgreSQLFactory jak pozostałe,
więc init_db(), migracje i janitor działają bez zmian; przy wydzieleniu serwisu wychodzą razem z modułem.

Odczyty idą bezpośrednio przez pool (nie AbstractTable.fetch_*), żeby błąd SQL był wyjątkiem, a nie
pustą listą - pusty panel z powodu błędu wyglądałby jak brak danych.
"""

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ....db.postgresql.tables.abstract_table import AbstractTable
from ..domain import Bar, Contract, FundingRate, UniverseMember

logger = logging.getLogger(__name__)


class QuantMarketDataTable(AbstractTable):
    """quant_contracts (katalog kontraktów perpetual USDT, flaga tracked), quant_bars (świece 1h),
    quant_funding (stawki fundingu), quant_universe (snapshoty uniwersum na początek miesiąca)."""

    EXTRA_TABLES = ("quant_bars", "quant_funding", "quant_universe")

    def create_table(self) -> str:
        return """
        CREATE TABLE IF NOT EXISTS quant_contracts (
            symbol VARCHAR(40) PRIMARY KEY,
            base VARCHAR(30) NOT NULL,
            quote VARCHAR(10) NOT NULL,
            status VARCHAR(30) NOT NULL,
            onboard_date BIGINT,
            tracked BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS quant_bars (
            symbol VARCHAR(40) NOT NULL,
            open_time BIGINT NOT NULL,
            open DOUBLE PRECISION NOT NULL,
            high DOUBLE PRECISION NOT NULL,
            low DOUBLE PRECISION NOT NULL,
            close DOUBLE PRECISION NOT NULL,
            volume DOUBLE PRECISION NOT NULL,
            quote_volume DOUBLE PRECISION NOT NULL,
            trades INTEGER NOT NULL,
            taker_buy_quote_volume DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (symbol, open_time)
        );
        CREATE INDEX IF NOT EXISTS idx_quant_bars_open_time ON quant_bars (open_time);
        CREATE TABLE IF NOT EXISTS quant_funding (
            symbol VARCHAR(40) NOT NULL,
            funding_time BIGINT NOT NULL,
            rate DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (symbol, funding_time)
        );
        CREATE TABLE IF NOT EXISTS quant_universe (
            snapshot_time BIGINT NOT NULL,
            symbol VARCHAR(40) NOT NULL,
            rank INTEGER NOT NULL,
            quote_volume DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (snapshot_time, symbol)
        );
        """

    # ─────────── AbstractTable (CRUD po symbolu kontraktu) ───────────

    async def create(self, **kwargs) -> Optional[int]:
        raise NotImplementedError("kontrakty zapisuje upsert_contracts")

    async def get_by_id(self, record_id: Any) -> Optional[Dict[str, Any]]:
        return await self.fetch_one("SELECT * FROM quant_contracts WHERE symbol = $1", str(record_id))

    async def update(self, record_id: Any, **kwargs) -> bool:
        raise NotImplementedError("kontrakty zapisuje upsert_contracts / set_tracked")

    async def delete(self, record_id: Any) -> bool:
        raise NotImplementedError("historia rynku nie jest usuwana")

    async def get_all(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        return await self.fetch_all("SELECT * FROM quant_contracts ORDER BY symbol LIMIT $1 OFFSET $2",
                                    limit, offset)

    # ─────────── pomocnicze ───────────

    async def _fetch(self, query: str, *args) -> List[Any]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(query, *args)

    async def _executemany(self, query: str, args: List[tuple]) -> None:
        if not args:
            return
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(query, args)

    # ─────────── kontrakty ───────────

    async def upsert_contracts(self, contracts: Sequence[Contract]) -> None:
        await self._executemany(
            """INSERT INTO quant_contracts (symbol, base, quote, status, onboard_date)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (symbol) DO UPDATE SET status = EXCLUDED.status, onboard_date = EXCLUDED.onboard_date,
                updated_at = NOW()""",
            [(c.symbol, c.base, c.quote, c.status, c.onboard_date) for c in contracts],
        )

    async def contracts(self) -> List[Contract]:
        rows = await self._fetch("SELECT symbol, base, quote, status, onboard_date FROM quant_contracts")
        return [Contract(**dict(r)) for r in rows]

    async def tracked_symbols(self) -> List[str]:
        rows = await self._fetch(
            "SELECT symbol FROM quant_contracts WHERE tracked AND status = 'TRADING' ORDER BY symbol")
        return [r["symbol"] for r in rows]

    async def set_tracked(self, symbols: Sequence[str]) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE quant_contracts SET tracked = TRUE, updated_at = NOW() WHERE symbol = ANY($1::text[])",
                list(symbols))

    # ─────────── świece i funding ───────────

    async def last_bar_times(self) -> Dict[str, int]:
        rows = await self._fetch("SELECT symbol, max(open_time) AS t FROM quant_bars GROUP BY symbol")
        return {r["symbol"]: int(r["t"]) for r in rows}

    async def upsert_bars(self, bars: Sequence[Bar]) -> None:
        await self._executemany(
            """INSERT INTO quant_bars (symbol, open_time, open, high, low, close, volume, quote_volume, trades,
                                       taker_buy_quote_volume)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            ON CONFLICT (symbol, open_time) DO UPDATE SET open = EXCLUDED.open, high = EXCLUDED.high,
                low = EXCLUDED.low, close = EXCLUDED.close, volume = EXCLUDED.volume,
                quote_volume = EXCLUDED.quote_volume, trades = EXCLUDED.trades,
                taker_buy_quote_volume = EXCLUDED.taker_buy_quote_volume""",
            [(b.symbol, b.open_time, b.open, b.high, b.low, b.close, b.volume, b.quote_volume, b.trades,
              b.taker_buy_quote_volume) for b in bars],
        )

    async def last_funding_times(self) -> Dict[str, int]:
        rows = await self._fetch("SELECT symbol, max(funding_time) AS t FROM quant_funding GROUP BY symbol")
        return {r["symbol"]: int(r["t"]) for r in rows}

    async def upsert_funding(self, rates: Sequence[FundingRate]) -> None:
        await self._executemany(
            """INSERT INTO quant_funding (symbol, funding_time, rate) VALUES ($1, $2, $3)
            ON CONFLICT (symbol, funding_time) DO UPDATE SET rate = EXCLUDED.rate""",
            [(f.symbol, f.funding_time, f.rate) for f in rates],
        )

    async def first_bar_time(self) -> Optional[int]:
        rows = await self._fetch("SELECT min(open_time) AS t FROM quant_bars")
        return int(rows[0]["t"]) if rows and rows[0]["t"] is not None else None

    async def quote_volume_stats(self, start: int, end: int) -> Dict[str, Tuple[float, int]]:
        rows = await self._fetch(
            """SELECT symbol, sum(quote_volume) AS vol, count(*) AS n FROM quant_bars
            WHERE open_time >= $1 AND open_time < $2 GROUP BY symbol""", start, end)
        return {r["symbol"]: (float(r["vol"]), int(r["n"])) for r in rows}

    async def bars(self, symbols: Sequence[str], start: int, end: int) -> List[Bar]:
        rows = await self._fetch(
            """SELECT symbol, open_time, open, high, low, close, volume, quote_volume, trades, taker_buy_quote_volume
            FROM quant_bars WHERE symbol = ANY($1::text[]) AND open_time >= $2 AND open_time <= $3
            ORDER BY open_time, symbol""", list(symbols), start, end)
        return [Bar(**dict(r)) for r in rows]

    async def funding(self, symbols: Sequence[str], start: int, end: int) -> List[FundingRate]:
        rows = await self._fetch(
            """SELECT symbol, funding_time, rate FROM quant_funding
            WHERE symbol = ANY($1::text[]) AND funding_time >= $2 AND funding_time <= $3
            ORDER BY funding_time""", list(symbols), start, end)
        return [FundingRate(**dict(r)) for r in rows]

    # ─────────── uniwersum ───────────

    async def replace_universe(self, members: Sequence[UniverseMember]) -> None:
        """Pełne przeliczenie w jednej transakcji - czytelnicy widzą stary albo nowy komplet, nigdy pół."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM quant_universe")
                if members:
                    await conn.executemany(
                        "INSERT INTO quant_universe (snapshot_time, symbol, rank, quote_volume) VALUES ($1, $2, $3, $4)",
                        [(m.snapshot_time, m.symbol, m.rank, m.quote_volume) for m in members])

    async def universe_snapshots(self, start: int, end: int) -> List[UniverseMember]:
        rows = await self._fetch(
            """SELECT snapshot_time, symbol, rank, quote_volume FROM quant_universe
            WHERE snapshot_time >= COALESCE(
                    (SELECT max(snapshot_time) FROM quant_universe WHERE snapshot_time <= $1), $1)
              AND snapshot_time <= $2
            ORDER BY snapshot_time, rank""", start, end)
        return [UniverseMember(**dict(r)) for r in rows]

    async def status(self) -> List[Dict[str, Any]]:
        """Stan danych per kontrakt (panel admina)."""
        rows = await self._fetch(
            """SELECT c.symbol, c.status, c.tracked, b.first_bar, b.last_bar, b.bars, f.last_funding
            FROM quant_contracts c
            LEFT JOIN (SELECT symbol, min(open_time) AS first_bar, max(open_time) AS last_bar, count(*) AS bars
                       FROM quant_bars GROUP BY symbol) b ON b.symbol = c.symbol
            LEFT JOIN (SELECT symbol, max(funding_time) AS last_funding FROM quant_funding GROUP BY symbol) f
                   ON f.symbol = c.symbol
            WHERE c.tracked OR b.bars IS NOT NULL
            ORDER BY c.symbol""")
        return [dict(r) for r in rows]
