"""
Tabele modułu execution (sekcja 14 projektu): quant_rebalances, quant_targets, quant_positions, quant_fills.

Pozycje netto mają własną tabelę zamiast trading_positions - tamta jest pod sygnały setupów (signal_id,
sl, tp NOT NULL). Konto, kapitał i dziennik są wspólne z kontami setupów: trading_accounts (strategy =
'formula'), trading_equity, trading_events.
"""

import json
from typing import Any, Dict, List, Optional, Sequence

from ....quant.execution.domain import Fill, Position
from .abstract_table import AbstractTable

JSON_COLUMNS = ("plan_json", "summary_json", "weights_json", "formulas_json", "meta_json")


def _json(value: Any) -> Optional[str]:
    return None if value is None else json.dumps(value)


def _row(record) -> Dict[str, Any]:
    out = dict(record)
    for key in JSON_COLUMNS:
        if isinstance(out.get(key), str):
            out[key] = json.loads(out[key])
    return out


def _position(r) -> Position:
    return Position(symbol=r["symbol"], qty=r["qty"], avg_price=r["avg_price"], realized_pnl=r["realized_pnl"],
                    fees=r["fees"], funding=r["funding"], mark_price=r["mark_price"], mark_time=r["mark_time"])


class QuantExecutionTable(AbstractTable):
    EXTRA_TABLES = ("quant_targets", "quant_positions", "quant_fills")

    def create_table(self) -> str:
        return """
        CREATE TABLE IF NOT EXISTS quant_rebalances (
            id BIGSERIAL PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES trading_accounts(id) ON DELETE CASCADE,
            at BIGINT NOT NULL,
            status VARCHAR(12) NOT NULL DEFAULT 'planned',
            reason TEXT,
            plan_json JSONB,
            summary_json JSONB,
            created_at BIGINT NOT NULL,
            finished_at BIGINT,
            UNIQUE (account_id, at)
        );
        CREATE TABLE IF NOT EXISTS quant_targets (
            id BIGSERIAL PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES trading_accounts(id) ON DELETE CASCADE,
            at BIGINT NOT NULL,
            weights_json JSONB NOT NULL,
            formulas_json JSONB NOT NULL,
            meta_json JSONB,
            UNIQUE (account_id, at)
        );
        CREATE TABLE IF NOT EXISTS quant_positions (
            account_id INTEGER NOT NULL REFERENCES trading_accounts(id) ON DELETE CASCADE,
            symbol VARCHAR(40) NOT NULL,
            qty DOUBLE PRECISION NOT NULL DEFAULT 0,
            avg_price DOUBLE PRECISION NOT NULL DEFAULT 0,
            realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0,
            fees DOUBLE PRECISION NOT NULL DEFAULT 0,
            funding DOUBLE PRECISION NOT NULL DEFAULT 0,
            mark_price DOUBLE PRECISION,
            mark_time BIGINT,
            rebalance_id BIGINT,
            PRIMARY KEY (account_id, symbol)
        );
        CREATE TABLE IF NOT EXISTS quant_fills (
            id BIGSERIAL PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES trading_accounts(id) ON DELETE CASCADE,
            rebalance_id BIGINT NOT NULL,
            client_order_id VARCHAR(64) NOT NULL UNIQUE,
            symbol VARCHAR(40) NOT NULL,
            side VARCHAR(4) NOT NULL CHECK (side IN ('buy', 'sell')),
            qty DOUBLE PRECISION NOT NULL,
            price DOUBLE PRECISION NOT NULL,
            fee DOUBLE PRECISION NOT NULL,
            reduce_only BOOLEAN NOT NULL,
            realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0,
            at BIGINT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_quant_fills_account ON quant_fills (account_id, id DESC);
        """

    # ─────────── AbstractTable (CRUD po id rebalansu) ───────────

    async def create(self, **kwargs) -> Optional[int]:
        return await self.create_rebalance(kwargs["account_id"], kwargs["at"], kwargs["created_at"])

    async def get_by_id(self, record_id: Any) -> Optional[Dict[str, Any]]:
        rows = await self._fetch("SELECT * FROM quant_rebalances WHERE id = $1", int(record_id))
        return _row(rows[0]) if rows else None

    async def update(self, record_id: Any, **kwargs) -> bool:
        await self.update_rebalance(int(record_id), **kwargs)
        return True

    async def delete(self, record_id: Any) -> bool:
        raise NotImplementedError("historia rebalansów jest tylko do dopisywania")

    async def get_all(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        rows = await self._fetch("SELECT * FROM quant_rebalances ORDER BY id DESC LIMIT $1 OFFSET $2", limit, offset)
        return [_row(r) for r in rows]

    async def _fetch(self, query: str, *args) -> List[Any]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(query, *args)

    # ─────────── pozycje i wypełnienia ───────────

    async def positions(self, account_id: int) -> Dict[str, Position]:
        rows = await self._fetch("SELECT * FROM quant_positions WHERE account_id = $1 ORDER BY symbol", account_id)
        return {r["symbol"]: _position(r) for r in rows}

    async def fill_by_client_id(self, client_order_id: str) -> Optional[Fill]:
        rows = await self._fetch("SELECT * FROM quant_fills WHERE client_order_id = $1", client_order_id)
        if not rows:
            return None
        r = rows[0]
        return Fill(r["client_order_id"], r["symbol"], r["side"], r["qty"], r["price"], r["fee"], r["at"],
                    r["reduce_only"], r["realized_pnl"])

    async def record_fill(self, account_id: int, rebalance_id: int, fill: Fill, position: Position) -> None:
        """Wypełnienie i nowy stan pozycji w jednej transakcji."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO quant_fills (account_id, rebalance_id, client_order_id, symbol, side, qty, price,
                        fee, reduce_only, realized_pnl, at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)""",
                    account_id, rebalance_id, fill.client_order_id, fill.symbol, fill.side, fill.qty, fill.price,
                    fill.fee, fill.reduce_only, fill.realized_pnl, fill.at)
                await self._upsert_position(conn, account_id, position, rebalance_id)

    async def save_positions(self, account_id: int, positions: Sequence[Position]) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for p in positions:
                    await self._upsert_position(conn, account_id, p, None)

    @staticmethod
    async def _upsert_position(conn, account_id: int, p: Position, rebalance_id: Optional[int]) -> None:
        await conn.execute(
            """INSERT INTO quant_positions (account_id, symbol, qty, avg_price, realized_pnl, fees, funding,
                mark_price, mark_time, rebalance_id) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            ON CONFLICT (account_id, symbol) DO UPDATE SET qty = EXCLUDED.qty, avg_price = EXCLUDED.avg_price,
                realized_pnl = EXCLUDED.realized_pnl, fees = EXCLUDED.fees, funding = EXCLUDED.funding,
                mark_price = EXCLUDED.mark_price, mark_time = EXCLUDED.mark_time,
                rebalance_id = COALESCE(EXCLUDED.rebalance_id, quant_positions.rebalance_id)""",
            account_id, p.symbol, p.qty, p.avg_price, p.realized_pnl, p.fees, p.funding, p.mark_price,
            p.mark_time, rebalance_id)

    async def fills(self, account_id: int, limit: int, offset: int) -> List[Dict[str, Any]]:
        rows = await self._fetch(
            "SELECT * FROM quant_fills WHERE account_id = $1 ORDER BY id DESC LIMIT $2 OFFSET $3",
            account_id, limit, offset)
        return [dict(r) for r in rows]

    # ─────────── rebalanse i cele ───────────

    async def rebalance_at(self, account_id: int, at: int) -> Optional[Dict[str, Any]]:
        rows = await self._fetch("SELECT * FROM quant_rebalances WHERE account_id = $1 AND at = $2", account_id, at)
        return _row(rows[0]) if rows else None

    async def create_rebalance(self, account_id: int, at: int, created_at: int) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                """INSERT INTO quant_rebalances (account_id, at, created_at) VALUES ($1, $2, $3)
                ON CONFLICT (account_id, at) DO UPDATE SET created_at = quant_rebalances.created_at
                RETURNING id""", account_id, at, created_at)

    async def update_rebalance(self, rebalance_id: int, status: str, reason: Optional[str] = None,
                               plan: Optional[Dict[str, Any]] = None, summary: Optional[Dict[str, Any]] = None,
                               finished_at: Optional[int] = None) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """UPDATE quant_rebalances SET status = $2, reason = COALESCE($3, reason),
                    plan_json = COALESCE($4::jsonb, plan_json), summary_json = COALESCE($5::jsonb, summary_json),
                    finished_at = COALESCE($6, finished_at) WHERE id = $1""",
                rebalance_id, status, reason, _json(plan), _json(summary), finished_at)

    async def last_rebalance(self, account_id: int, before: int) -> Optional[Dict[str, Any]]:
        rows = await self._fetch(
            """SELECT id, at, status FROM quant_rebalances WHERE account_id = $1 AND at < $2
            ORDER BY at DESC LIMIT 1""", account_id, before)
        return dict(rows[0]) if rows else None

    async def rebalances(self, account_id: int, limit: int, offset: int) -> List[Dict[str, Any]]:
        rows = await self._fetch(
            """SELECT r.*, t.weights_json, t.formulas_json, t.meta_json FROM quant_rebalances r
            LEFT JOIN quant_targets t ON t.account_id = r.account_id AND t.at = r.at
            WHERE r.account_id = $1 ORDER BY r.at DESC LIMIT $2 OFFSET $3""", account_id, limit, offset)
        return [_row(r) for r in rows]

    async def save_target(self, account_id: int, at: int, weights: Dict[str, float],
                          formulas: List[Dict[str, Any]], meta: Dict[str, Any]) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO quant_targets (account_id, at, weights_json, formulas_json, meta_json)
                VALUES ($1, $2, $3::jsonb, $4::jsonb, $5::jsonb)
                ON CONFLICT (account_id, at) DO UPDATE SET weights_json = EXCLUDED.weights_json,
                    formulas_json = EXCLUDED.formulas_json, meta_json = EXCLUDED.meta_json""",
                account_id, at, _json(weights), _json(formulas), _json(meta))

    async def latest_target(self, account_id: int) -> Optional[Dict[str, Any]]:
        rows = await self._fetch(
            "SELECT * FROM quant_targets WHERE account_id = $1 ORDER BY at DESC LIMIT 1", account_id)
        return _row(rows[0]) if rows else None

    async def target_at(self, account_id: int, at: int) -> Optional[Dict[str, Any]]:
        rows = await self._fetch("SELECT * FROM quant_targets WHERE account_id = $1 AND at = $2", account_id, at)
        return _row(rows[0]) if rows else None
