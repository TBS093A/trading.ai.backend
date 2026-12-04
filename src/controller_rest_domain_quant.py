"""
REST API Controller - quant (docs/design/quant-formula-engine.md).

F1 - DSL wzorów:
GET  /quant/dsl                  specyfikacja DSL-a z rejestru operatorów: zmienne, operatory, okna,
                                 limity, semantyka (to samo dostanie LLM w prompcie).
POST /quant/formulas/validate    {"formula": "..."} -> postać kanoniczna, fingerprint, warmup i złożoność,
                                 albo błąd z pozycją w tekście. Niczego nie zapisuje (edytor na froncie).

F2 - research (sito, księga prób, baseline'y):
POST /quant/research/runs        (admin) {"generator": "baseline"|"random", "n", "seed"} -> task_id
                                 (Celery, analysis_queue); każdy kandydat trafia do księgi prób.
GET  /quant/research/runs        przebiegi (najnowsze pierwsze); /runs/{id} = przebieg z raportem.
GET  /quant/trials               księga prób (filtry generator, outcome, run_id).
GET  /quant/trials/stats         N prób, różne wzory, odsetek przejść sita per generator.
POST /quant/formulas/backtest    {"formula"} -> walidacja od razu, backtest w tle (task_id + fingerprint).
GET  /quant/backtests/{hash}     wyniki ostatniej oceny wzoru: DEV i VALIDATION, krzywa kapitału.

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
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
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


async def get_research():
    return wiring.research_service(await get_db())


def _enqueue(task_name: str, **kwargs) -> str:
    from .celery_tasks import quant_tasks

    task, queue = {"sync": (quant_tasks.quant_market_data_sync_task, "sync_queue"),
                   "universe": (quant_tasks.quant_universe_rebuild_task, "sync_queue"),
                   "research": (quant_tasks.quant_research_run_task, "analysis_queue"),
                   "backtest": (quant_tasks.quant_formula_backtest_task, "analysis_queue")}[task_name]
    return task.apply_async(kwargs=kwargs, queue=queue).id


class FormulaIn(BaseModel):
    formula: str = Field(..., max_length=formula.spec.MAX_FORMULA_LENGTH)


class BacktestIn(FormulaIn):
    hypothesis: str = Field(default="", max_length=500)


class ResearchRunIn(BaseModel):
    generator: Literal["baseline", "random"] = "baseline"
    n: Optional[int] = Field(default=None, ge=1, le=500, description="liczba wzorów losowych")
    seed: Optional[int] = None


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


@router.post("/formulas/backtest", status_code=202)
async def backtest_formula(body: BacktestIn):
    try:
        compiled = formula.compile_formula(body.formula)
    except formula.FormulaError as e:
        raise HTTPException(status_code=422, detail=e.as_dict())
    task_id = await asyncio.to_thread(_enqueue, "backtest", formula=body.formula, hypothesis=body.hypothesis)
    return {"task_id": task_id, "fingerprint": compiled.fingerprint, "canonical": compiled.canonical}


@router.get("/backtests/{fingerprint}")
async def backtests(fingerprint: str, service=Depends(get_research)):
    rows = await service.repo.backtests(fingerprint)
    if not rows:
        raise HTTPException(status_code=404, detail="no backtest for this formula yet")
    return {"fingerprint": fingerprint, "trial_id": rows[0]["trial_id"], "periods": rows}


@router.post("/research/runs", status_code=202)
async def start_research_run(body: ResearchRunIn, current_user: AuthUser = Depends(require_admin)):
    task_id = await asyncio.to_thread(_enqueue, "research", generator=body.generator, n=body.n, seed=body.seed)
    logger.info(f"Quant research {body.generator} zlecony ręcznie, task {task_id}")
    return {"task_id": task_id}


@router.get("/research/runs")
async def research_runs(limit: int = Query(default=50, ge=1, le=500), offset: int = Query(default=0, ge=0),
                        service=Depends(get_research)):
    return {"runs": await service.repo.runs(limit, offset)}


@router.get("/research/runs/{run_id}")
async def research_run(run_id: int, service=Depends(get_research)):
    run = await service.repo.run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run not found")
    return run


@router.get("/trials")
async def trials(generator: Optional[str] = None, outcome: Optional[str] = None, run_id: Optional[int] = None,
                 limit: int = Query(default=100, ge=1, le=1000), offset: int = Query(default=0, ge=0),
                 service=Depends(get_research)):
    return {"trials": await service.repo.trials(generator, outcome, run_id, limit, offset)}


@router.get("/trials/stats")
async def trial_stats(service=Depends(get_research)):
    return await service.trial_stats()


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
