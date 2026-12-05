"""
Tabele modułu research: księga prób, wyniki backtestów, przebiegi generatora (sekcja 14 projektu).

quant_trials nigdy nie jest kasowane - to podstawa korekty za wielokrotne testowanie (deflated Sharpe).
quant_generation_runs należy docelowo do modułu generator (F4); do tego czasu przebiegi baseline'ów
i generatora losowego zapisuje research.
"""

import json
from typing import Any, Dict, List, Optional, Sequence, Set

from .abstract_table import AbstractTable

TRIAL_COLUMNS = ("generation_run_id", "generator", "formula", "formula_hash", "canonical", "hypothesis", "at",
                 "outcome", "stage", "reject_reason", "sr_period", "engine_version")


def _json(value: Any) -> Optional[str]:
    return None if value is None else json.dumps(value)


def _row(record) -> Dict[str, Any]:
    out = dict(record)
    for key in ("params_json", "summary_json", "metrics_json", "equity_json"):
        if isinstance(out.get(key), str):
            out[key] = json.loads(out[key])
    return out


class QuantResearchTable(AbstractTable):
    EXTRA_TABLES = ("quant_backtests", "quant_generation_runs")

    def create_table(self) -> str:
        return """
        CREATE TABLE IF NOT EXISTS quant_generation_runs (
            id SERIAL PRIMARY KEY,
            created_at BIGINT NOT NULL,
            finished_at BIGINT,
            generator VARCHAR(30) NOT NULL,
            provider VARCHAR(50),
            model VARCHAR(100),
            context_hash VARCHAR(64),
            prompt_tokens INTEGER,
            output_tokens INTEGER,
            cost_usd NUMERIC(12, 6),
            as_of BIGINT NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'running',
            n_proposed INTEGER NOT NULL DEFAULT 0,
            n_valid INTEGER NOT NULL DEFAULT 0,
            n_validated INTEGER NOT NULL DEFAULT 0,
            params_json JSONB,
            summary_json JSONB,
            error TEXT
        );
        CREATE TABLE IF NOT EXISTS quant_trials (
            id SERIAL PRIMARY KEY,
            formula_id INTEGER,
            generation_run_id INTEGER,
            generator VARCHAR(30) NOT NULL,
            formula TEXT NOT NULL,
            formula_hash VARCHAR(64),
            canonical TEXT,
            hypothesis TEXT,
            at BIGINT NOT NULL,
            outcome VARCHAR(20) NOT NULL,
            stage VARCHAR(30) NOT NULL,
            reject_reason TEXT,
            sr_period DOUBLE PRECISION,
            engine_version INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_quant_trials_hash ON quant_trials (formula_hash);
        CREATE INDEX IF NOT EXISTS idx_quant_trials_run ON quant_trials (generation_run_id);
        CREATE TABLE IF NOT EXISTS quant_backtests (
            id SERIAL PRIMARY KEY,
            formula_id INTEGER,
            formula_hash VARCHAR(64) NOT NULL,
            trial_id INTEGER NOT NULL,
            period VARCHAR(30) NOT NULL,
            start_time BIGINT NOT NULL,
            end_time BIGINT NOT NULL,
            metrics_json JSONB NOT NULL,
            equity_json JSONB,
            engine_version INTEGER NOT NULL,
            created_at BIGINT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_quant_backtests_hash ON quant_backtests (formula_hash, id DESC);
        """

    # ─────────── AbstractTable (CRUD po id próby) ───────────

    async def create(self, **kwargs) -> Optional[int]:
        return await self.record_trial(kwargs)

    async def get_by_id(self, record_id: Any) -> Optional[Dict[str, Any]]:
        return await self.fetch_one("SELECT * FROM quant_trials WHERE id = $1", int(record_id))

    async def update(self, record_id: Any, **kwargs) -> bool:
        raise NotImplementedError("księga prób jest tylko do dopisywania")

    async def delete(self, record_id: Any) -> bool:
        raise NotImplementedError("księga prób jest tylko do dopisywania")

    async def get_all(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        return await self.trials(None, None, None, limit, offset)

    # ─────────── pomocnicze (błąd SQL = wyjątek, nie pusta lista) ───────────

    async def _fetch(self, query: str, *args) -> List[Any]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(query, *args)

    # ─────────── przebiegi ───────────

    async def create_run(self, generator: str, as_of: int, params: Dict[str, Any], created_at: int) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                """INSERT INTO quant_generation_runs (created_at, generator, as_of, params_json)
                VALUES ($1, $2, $3, $4::jsonb) RETURNING id""", created_at, generator, as_of, _json(params))

    async def finish_run(self, run_id: int, status: str, n_proposed: int, n_valid: int, n_validated: int,
                         summary: Dict[str, Any], error: Optional[str], finished_at: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """UPDATE quant_generation_runs SET status = $2, n_proposed = $3, n_valid = $4, n_validated = $5,
                    summary_json = $6::jsonb, error = $7, finished_at = $8 WHERE id = $1""",
                run_id, status, n_proposed, n_valid, n_validated, _json(summary), error, finished_at)

    async def update_run_llm(self, run_id: int, provider: str, model: str, context_hash: str,
                             prompt_tokens: Optional[int], output_tokens: Optional[int],
                             cost_usd: Optional[float]) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """UPDATE quant_generation_runs SET provider = $2, model = $3, context_hash = $4,
                    prompt_tokens = $5, output_tokens = $6, cost_usd = $7 WHERE id = $1""",
                run_id, provider, model, context_hash, prompt_tokens, output_tokens, cost_usd)

    async def llm_cost_since(self, start_ms: int) -> float:
        rows = await self._fetch(
            "SELECT COALESCE(sum(cost_usd), 0) AS cost FROM quant_generation_runs WHERE created_at >= $1", start_ms)
        return float(rows[0]["cost"])

    async def runs(self, limit: int, offset: int) -> List[Dict[str, Any]]:
        rows = await self._fetch(
            """SELECT id, created_at, finished_at, generator, provider, model, as_of, status, n_proposed, n_valid,
                      n_validated, prompt_tokens, output_tokens, cost_usd::float AS cost_usd, params_json, error
            FROM quant_generation_runs ORDER BY id DESC LIMIT $1 OFFSET $2""", limit, offset)
        return [_row(r) for r in rows]

    async def run(self, run_id: int) -> Optional[Dict[str, Any]]:
        rows = await self._fetch("SELECT * FROM quant_generation_runs WHERE id = $1", run_id)
        return _row(rows[0]) if rows else None

    # ─────────── księga prób ───────────

    async def ledger(self, engine_version: Optional[int] = None) -> Dict[str, Optional[float]]:
        rows = await self._fetch(
            """SELECT DISTINCT ON (formula_hash) formula_hash, sr_period FROM quant_trials
            WHERE formula_hash IS NOT NULL AND stage <> 'dedupe'
              AND ($1::int IS NULL OR engine_version = $1)
            ORDER BY formula_hash, id DESC""", engine_version)
        return {r["formula_hash"]: r["sr_period"] for r in rows}

    async def trial_hashes(self) -> Set[str]:
        rows = await self._fetch(
            """SELECT DISTINCT formula_hash FROM quant_trials
            WHERE formula_hash IS NOT NULL AND stage <> 'dedupe'""")
        return {r["formula_hash"] for r in rows}

    async def record_trial(self, trial: Dict[str, Any]) -> int:
        values = [trial.get(c) for c in TRIAL_COLUMNS]
        placeholders = ", ".join(f"${i}" for i in range(1, len(TRIAL_COLUMNS) + 1))
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                f"INSERT INTO quant_trials ({', '.join(TRIAL_COLUMNS)}) VALUES ({placeholders}) RETURNING id",
                *values)

    async def save_backtests(self, rows: Sequence[Dict[str, Any]]) -> None:
        if not rows:
            return
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(
                    """INSERT INTO quant_backtests (formula_hash, trial_id, period, start_time, end_time,
                        metrics_json, equity_json, engine_version, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9)""",
                    [(r["formula_hash"], r["trial_id"], r["period"], r["start_time"], r["end_time"],
                      _json(r["metrics"]), _json(r.get("equity")), r["engine_version"], r["created_at"])
                     for r in rows])

    async def trials(self, generator: Optional[str], outcome: Optional[str], run_id: Optional[int],
                     limit: int, offset: int) -> List[Dict[str, Any]]:
        rows = await self._fetch(
            """SELECT * FROM quant_trials
            WHERE ($1::text IS NULL OR generator = $1) AND ($2::text IS NULL OR outcome = $2)
              AND ($3::int IS NULL OR generation_run_id = $3)
            ORDER BY id DESC LIMIT $4 OFFSET $5""", generator, outcome, run_id, limit, offset)
        return [dict(r) for r in rows]

    async def trial_stats(self) -> Dict[str, Any]:
        rows = await self._fetch(
            """SELECT generator, outcome, stage, count(*) AS n, count(DISTINCT formula_hash) AS formulas
            FROM quant_trials GROUP BY generator, outcome, stage ORDER BY generator, outcome, stage""")
        total = await self._fetch(
            """SELECT count(*) AS trials, count(DISTINCT formula_hash) AS formulas FROM quant_trials""")
        return {"trials": int(total[0]["trials"]), "formulas": int(total[0]["formulas"]),
                "groups": [dict(r) for r in rows]}

    async def backtests(self, fingerprint: str) -> List[Dict[str, Any]]:
        """Wyniki ostatniej oceny wzoru (najnowsza próba z backtestem)."""
        rows = await self._fetch(
            """SELECT * FROM quant_backtests
            WHERE trial_id = (SELECT max(trial_id) FROM quant_backtests WHERE formula_hash = $1)
            ORDER BY id""", fingerprint)
        return [_row(r) for r in rows]
