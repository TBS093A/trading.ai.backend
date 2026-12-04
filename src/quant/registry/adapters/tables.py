"""
Tabele modułu registry: quant_formulas (projekcja stanu), quant_formula_events (pełna historia, tylko
dopisywanie), quant_outbox (transactional outbox - zdarzenia dla execution / portfolio od F4).

Zmiana statusu, zdarzenie i wpis w outboxie idą w jednej transakcji; UPDATE z warunkiem na poprzedni
status chroni przed równoległą zmianą (optimistic concurrency).
"""

import json
from typing import Any, Dict, List, Optional, Sequence

from ....db.postgresql.tables.abstract_table import AbstractTable
from ..domain import Formula

FORMULA_COLUMNS = ("formula_hash", "formula", "canonical", "status", "generator", "created_at", "status_changed_at",
                   "hypothesis", "family", "parent_hash", "generation_run_id", "last_trial_id", "score")
UPDATABLE = ("status_changed_at", "holdout_checked_at", "metrics")


def _json(value: Any) -> Optional[str]:
    return None if value is None else json.dumps(value)


def _load(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _formula(record) -> Formula:
    row = dict(record)
    row["metrics"] = _load(row.pop("metrics_json", None)) or {}
    row.pop("dsl_version", None)
    return Formula(**row)


class QuantRegistryTable(AbstractTable):
    EXTRA_TABLES = ("quant_formula_events", "quant_outbox")

    def create_table(self) -> str:
        return """
        CREATE TABLE IF NOT EXISTS quant_formulas (
            id SERIAL PRIMARY KEY,
            formula_hash VARCHAR(64) NOT NULL UNIQUE,
            formula TEXT NOT NULL,
            canonical TEXT NOT NULL,
            status VARCHAR(20) NOT NULL,
            generator VARCHAR(30) NOT NULL,
            hypothesis TEXT,
            family VARCHAR(30),
            parent_hash VARCHAR(64),
            generation_run_id INTEGER,
            last_trial_id INTEGER,
            score DOUBLE PRECISION,
            metrics_json JSONB,
            dsl_version INTEGER NOT NULL DEFAULT 1,
            holdout_checked_at BIGINT,
            created_at BIGINT NOT NULL,
            status_changed_at BIGINT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_quant_formulas_status ON quant_formulas (status);
        CREATE INDEX IF NOT EXISTS idx_quant_formulas_parent ON quant_formulas (parent_hash);
        CREATE TABLE IF NOT EXISTS quant_formula_events (
            id SERIAL PRIMARY KEY,
            formula_id INTEGER NOT NULL,
            at BIGINT NOT NULL,
            kind VARCHAR(30) NOT NULL,
            from_status VARCHAR(20),
            to_status VARCHAR(20),
            actor VARCHAR(100) NOT NULL,
            reason TEXT,
            metrics_json JSONB
        );
        CREATE INDEX IF NOT EXISTS idx_quant_formula_events_formula ON quant_formula_events (formula_id, id);
        CREATE INDEX IF NOT EXISTS idx_quant_formula_events_kind ON quant_formula_events (kind, at);
        CREATE TABLE IF NOT EXISTS quant_outbox (
            id BIGSERIAL PRIMARY KEY,
            at BIGINT NOT NULL,
            topic VARCHAR(60) NOT NULL,
            payload_json JSONB NOT NULL,
            published_at BIGINT
        );
        CREATE INDEX IF NOT EXISTS idx_quant_outbox_unpublished ON quant_outbox (id) WHERE published_at IS NULL;
        """

    # ─────────── AbstractTable ───────────

    async def create(self, **kwargs) -> Optional[int]:
        raise NotImplementedError("wzory zapisuje insert (razem ze zdarzeniem)")

    async def get_by_id(self, record_id: Any) -> Optional[Dict[str, Any]]:
        f = await self.get(int(record_id))
        return f.as_dict() if f else None

    async def update(self, record_id: Any, **kwargs) -> bool:
        raise NotImplementedError("status zmienia tylko transition")

    async def delete(self, record_id: Any) -> bool:
        raise NotImplementedError("wzory i ich historia nie są usuwane")

    async def get_all(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        return [f.as_dict() for f in await self.list(None, limit, offset)]

    async def _fetch(self, query: str, *args) -> List[Any]:
        async with self.pool.acquire() as conn:
            return await conn.fetch(query, *args)

    # ─────────── wzory ───────────

    async def get(self, formula_id: int) -> Optional[Formula]:
        rows = await self._fetch("SELECT * FROM quant_formulas WHERE id = $1", formula_id)
        return _formula(rows[0]) if rows else None

    async def by_hash(self, formula_hash: str) -> Optional[Formula]:
        rows = await self._fetch("SELECT * FROM quant_formulas WHERE formula_hash = $1", formula_hash)
        return _formula(rows[0]) if rows else None

    async def list(self, statuses: Optional[Sequence[str]], limit: int, offset: int) -> List[Formula]:
        rows = await self._fetch(
            """SELECT * FROM quant_formulas WHERE ($1::text[] IS NULL OR status = ANY($1::text[]))
            ORDER BY id DESC LIMIT $2 OFFSET $3""", list(statuses) if statuses else None, limit, offset)
        return [_formula(r) for r in rows]

    async def children(self, formula_hash: str) -> List[Formula]:
        rows = await self._fetch("SELECT * FROM quant_formulas WHERE parent_hash = $1 ORDER BY id", formula_hash)
        return [_formula(r) for r in rows]

    @staticmethod
    async def _event(conn, formula_id: int, event: Dict[str, Any]) -> None:
        await conn.execute(
            """INSERT INTO quant_formula_events (formula_id, at, kind, from_status, to_status, actor, reason,
                                                 metrics_json)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)""",
            formula_id, event["at"], event["kind"], event.get("from_status"), event.get("to_status"),
            event["actor"], event.get("reason"), _json(event.get("metrics")))

    async def insert(self, formula: Formula, event: Dict[str, Any]) -> int:
        values = [getattr(formula, c) for c in FORMULA_COLUMNS]
        placeholders = ", ".join(f"${i}" for i in range(1, len(values) + 1))
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                formula_id = await conn.fetchval(
                    f"""INSERT INTO quant_formulas ({', '.join(FORMULA_COLUMNS)}, metrics_json)
                    VALUES ({placeholders}, ${len(values) + 1}::jsonb) RETURNING id""",
                    *values, _json(formula.metrics))
                await self._event(conn, formula_id, event)
        return formula_id

    async def update_evaluation(self, formula_id: int, last_trial_id: Optional[int], score: Optional[float],
                                metrics: Dict[str, Any], holdout_checked_at: Optional[int] = None) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """UPDATE quant_formulas SET last_trial_id = COALESCE($2, last_trial_id), score = $3,
                    metrics_json = $4::jsonb, holdout_checked_at = COALESCE(holdout_checked_at, $5)
                WHERE id = $1""", formula_id, last_trial_id, score, _json(metrics), holdout_checked_at)

    async def transition(self, formula_id: int, from_status: str, to_status: str, event: Dict[str, Any],
                         outbox: Optional[Dict[str, Any]], updates: Optional[Dict[str, Any]] = None) -> bool:
        updates = updates or {}
        unknown = set(updates) - set(UPDATABLE)
        if unknown:
            raise ValueError(f"cannot update {sorted(unknown)}")
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                changed = await conn.fetchval(
                    """UPDATE quant_formulas SET status = $3,
                        status_changed_at = COALESCE($4, status_changed_at),
                        holdout_checked_at = COALESCE(holdout_checked_at, $5),
                        metrics_json = COALESCE($6::jsonb, metrics_json)
                    WHERE id = $1 AND status = $2 RETURNING id""",
                    formula_id, from_status, to_status, updates.get("status_changed_at"),
                    updates.get("holdout_checked_at"), _json(updates.get("metrics")))
                if changed is None:
                    return False
                await self._event(conn, formula_id, event)
                if outbox is not None:
                    await conn.execute(
                        "INSERT INTO quant_outbox (at, topic, payload_json) VALUES ($1, $2, $3::jsonb)",
                        outbox["at"], outbox["topic"], _json(outbox["payload"]))
        return True

    # ─────────── historia ───────────

    async def events(self, formula_id: int) -> List[Dict[str, Any]]:
        rows = await self._fetch("SELECT * FROM quant_formula_events WHERE formula_id = $1 ORDER BY id", formula_id)
        out = []
        for r in rows:
            row = dict(r)
            row["metrics"] = _load(row.pop("metrics_json", None))
            out.append(row)
        return out

    async def last_event_at(self, kind: str) -> Optional[int]:
        rows = await self._fetch("SELECT max(at) AS at FROM quant_formula_events WHERE kind = $1", kind)
        return int(rows[0]["at"]) if rows and rows[0]["at"] is not None else None

    async def outbox_pending(self, limit: int = 100) -> List[Dict[str, Any]]:
        rows = await self._fetch(
            "SELECT * FROM quant_outbox WHERE published_at IS NULL ORDER BY id LIMIT $1", limit)
        return [{**dict(r), "payload_json": _load(r["payload_json"])} for r in rows]

    async def publish(self, topic: str, payload: Dict[str, Any], at: int) -> None:
        """Zdarzenie spoza przejścia statusu (execution, monitor) - port Outbox tych modułów."""
        async with self.pool.acquire() as conn:
            await conn.execute("INSERT INTO quant_outbox (at, topic, payload_json) VALUES ($1, $2, $3::jsonb)",
                               at, topic, _json(payload))

    async def last_topic_at(self, topic: str, formula_id: int) -> Optional[int]:
        """Kiedy ostatnio wysłano `topic` dla wzoru (deduplikacja przypomnień monitora)."""
        rows = await self._fetch(
            "SELECT max(at) AS at FROM quant_outbox WHERE topic = $1 AND payload_json->>'formula_id' = $2",
            topic, str(formula_id))
        return int(rows[0]["at"]) if rows and rows[0]["at"] is not None else None

    async def outbox_mark_published(self, ids: Sequence[int], at: int) -> None:
        if not ids:
            return
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE quant_outbox SET published_at = $2 WHERE id = ANY($1::bigint[])",
                               list(ids), at)
