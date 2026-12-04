"""
REST API Controller - quant (docs/design/quant-formula-engine.md).

F1 - DSL wzorów:
GET  /quant/dsl                  specyfikacja DSL-a z rejestru operatorów: zmienne, operatory, okna,
                                 limity, semantyka (to samo dostanie LLM w prompcie).
POST /quant/formulas/validate    {"formula": "..."} -> postać kanoniczna, fingerprint, warmup i złożoność,
                                 albo błąd z pozycją w tekście. Niczego nie zapisuje (edytor na froncie).

F0 - dane rynkowe:

GET  /quant/market-data/status   stan danych per kontrakt: status na giełdzie, czy śledzony, pierwsza
                                 i ostatnia świeca 1h, liczba świec, ostatni funding.
POST /quant/market-data/sync     (admin) zleca przebieg synchronizacji teraz (Celery, sync_queue);
                                 przebieg ma budżet zapytań - backfill 3 lat rozkłada się na kilka.
GET  /quant/universe?at=<ms>     uniwersum obowiązujące w chwili `at` (domyślnie teraz): snapshot z
                                 początku miesiąca, ranking wg wolumenu z 30 dni przed snapshotem.
POST /quant/universe/rebuild     (admin) zleca przeliczenie wszystkich snapshotów uniwersum.
"""

import asyncio
import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from .auth import AuthUser, require_admin, require_auth
from .db.database_facade import DatabaseFacade
from .db.postgresql.database_postgresql import DatabasePostgreSQL
from .quant import formula, wiring

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_auth)])
PREFIX = "/quant"
TAGS = ["Quant"]

db_instance: Optional[DatabasePostgreSQL] = None
db_lock: asyncio.Lock = asyncio.Lock()


async def get_db() -> DatabasePostgreSQL:
    global db_instance
    if db_instance is not None:
        return db_instance
    async with db_lock:
        if db_instance is None:
            new_instance = DatabaseFacade().get_database_postgresql()
            await new_instance.init_db()
            db_instance = new_instance
    return db_instance


async def get_market_data():
    return wiring.market_data_service(await get_db())


def _enqueue(task_name: str) -> str:
    from .celery_tasks import quant_tasks

    task = {"sync": quant_tasks.quant_market_data_sync_task,
            "universe": quant_tasks.quant_universe_rebuild_task}[task_name]
    return task.apply_async(queue="sync_queue").id


class FormulaIn(BaseModel):
    formula: str = Field(..., max_length=formula.spec.MAX_FORMULA_LENGTH)


@router.get("/dsl")
async def dsl():
    return formula.dsl_spec()


@router.post("/formulas/validate")
async def validate_formula(body: FormulaIn):
    try:
        compiled = formula.compile_formula(body.formula)
    except formula.FormulaError as e:
        return {"valid": False, "error": e.as_dict()}
    return {"valid": True, **compiled.as_dict()}


@router.get("/market-data/status")
async def market_data_status(service=Depends(get_market_data)):
    rows = await service.repo.status()
    return {
        "contracts": rows,
        "tracked": sum(1 for r in rows if r["tracked"]),
        "bars": sum(r["bars"] or 0 for r in rows),
        "settings": service.settings.__dict__,
    }


@router.post("/market-data/sync")
async def run_market_data_sync(current_user: AuthUser = Depends(require_admin)):
    task_id = await asyncio.to_thread(_enqueue, "sync")
    logger.info(f"Quant market data sync zlecony ręcznie, task {task_id}")
    return {"task_id": task_id}


@router.get("/universe")
async def universe(at: Optional[int] = Query(default=None, description="chwila (ms UTC); domyślnie teraz"),
                   service=Depends(get_market_data)):
    at_ms = at if at is not None else int(time.time() * 1000)
    members = await service.universe_at(at_ms)
    return {"at": at_ms, "snapshot_time": members[0]["snapshot_time"] if members else None,
            "members": members}


@router.post("/universe/rebuild")
async def rebuild_universe(current_user: AuthUser = Depends(require_admin)):
    task_id = await asyncio.to_thread(_enqueue, "universe")
    logger.info(f"Quant universe rebuild zlecony ręcznie, task {task_id}")
    return {"task_id": task_id}
