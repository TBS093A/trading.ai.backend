"""Tabela modułu monitor: quant_formula_daily - dzienny wynik aktywnego wzoru na danych po promocji."""

from typing import Any, Dict, List, Optional, Sequence

from ....db.postgresql.tables.abstract_table import AbstractTable


class QuantMonitorTable(AbstractTable):
    def create_table(self) -> str:
        return """
        CREATE TABLE IF NOT EXISTS quant_formula_daily (
            formula_id INTEGER NOT NULL REFERENCES quant_formulas(id) ON DELETE CASCADE,
            day BIGINT NOT NULL,
            ic DOUBLE PRECISION,
            rank_ic DOUBLE PRECISION,
            net DOUBLE PRECISION,
            turnover DOUBLE PRECISION,
            PRIMARY KEY (formula_id, day)
        );
        """

    async def create(self, **kwargs) -> Optional[int]:
        await self.upsert_daily(kwargs["formula_id"], [kwargs])
        return kwargs["formula_id"]

    async def get_by_id(self, record_id: Any) -> Optional[Dict[str, Any]]:
        rows = await self.daily(int(record_id))
        return {"formula_id": int(record_id), "days": rows} if rows else None

    async def update(self, record_id: Any, **kwargs) -> bool:
        raise NotImplementedError("zapis przez upsert_daily")

    async def delete(self, record_id: Any) -> bool:
        raise NotImplementedError("historia dzienna jest tylko do dopisywania")

    async def get_all(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        rows = await self._fetch("SELECT * FROM quant_formula_daily ORDER BY day DESC LIMIT $1 OFFSET $2",
                                 limit, offset)
        return [dict(r) for r in rows]

    async def _fetch(self, query: str, *args) -> List[Any]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(query, *args)

    async def upsert_daily(self, formula_id: int, rows: Sequence[Dict[str, Any]]) -> None:
        if not rows:
            return
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(
                    """INSERT INTO quant_formula_daily (formula_id, day, ic, rank_ic, net, turnover)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (formula_id, day) DO UPDATE SET ic = EXCLUDED.ic, rank_ic = EXCLUDED.rank_ic,
                        net = EXCLUDED.net, turnover = EXCLUDED.turnover""",
                    [(formula_id, r["day"], r.get("ic"), r.get("rank_ic"), r.get("net"), r.get("turnover"))
                     for r in rows])

    async def daily(self, formula_id: int, since: Optional[int] = None) -> List[Dict[str, Any]]:
        rows = await self._fetch(
            """SELECT day, ic, rank_ic, net, turnover FROM quant_formula_daily
            WHERE formula_id = $1 AND ($2::bigint IS NULL OR day >= $2) ORDER BY day""", formula_id, since)
        return [dict(r) for r in rows]

    async def first_day(self, formula_id: int) -> Optional[int]:
        rows = await self._fetch("SELECT min(day) AS day FROM quant_formula_daily WHERE formula_id = $1", formula_id)
        return int(rows[0]["day"]) if rows and rows[0]["day"] is not None else None
