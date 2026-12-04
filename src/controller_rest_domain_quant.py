"""
REST API Controller - quant (docs/design/quant-formula-engine.md).

F1 - DSL wzorów:
GET  /quant/dsl                  specyfikacja DSL-a z rejestru operatorów: zmienne, operatory, okna,
                                 limity, semantyka (to samo dostanie LLM w prompcie).
POST /quant/formulas/validate    {"formula": "..."} -> postać kanoniczna, fingerprint, warmup i złożoność,
                                 albo błąd z pozycją w tekście. Niczego nie zapisuje (edytor na froncie).

F3 - rejestr wzorów:
GET  /quant/formulas?status=     wzory (filtr statusów po przecinku) z ostatnimi metrykami.
GET  /quant/formulas/{id}        szczegóły + backtesty ostatniej oceny (DEV, VALIDATION, HOLDOUT).
GET  /quant/formulas/{id}/trace  historia zdarzeń i genealogia (parent_hash, potomkowie).
POST /quant/formulas             (admin) ręczny wzór przez to samo sito, wynik w rejestrze (202).
POST /quant/formulas/{id}/promote  (admin) paper -> live; 409, gdy guard nie pozwala.
POST /quant/formulas/{id}/retire   (admin) emerytura wzoru paper / live.
POST /quant/registry/promote     (admin) przebieg promocji validated -> paper teraz (202).
GET  /quant/generator/context    (admin) podgląd promptu LLM-a (bez wywołania i kosztu).
POST /quant/generator/run        (admin) przebieg generatora LLM + grupa kontrolna teraz (202).

F4 - portfel wzorów na koncie paper, monitor:
POST /quant/accounts             (admin) konto paper strategy='formula' (ustawienia portfela / wykonania).
GET  /quant/accounts             konta wzorów: kapitał, pozycje netto, ostatnie wagi docelowe.
GET  /quant/accounts/{id}        jedno konto; /rebalances - historia rebalansów z wagami; /fills - wypełnienia.
POST /quant/rebalance            (admin) rebalans teraz (202); normalnie codziennie 00:05 UTC.
POST /quant/monitor              (admin) monitor teraz (202); normalnie codziennie 00:30 UTC.
GET  /quant/monitor/report       realne IC vs backtest (DEV / VALIDATION / HOLDOUT) per aktywny wzór.
GET  /quant/formulas/{id}/daily  dzienne IC, rank IC i wynik wzoru od wejścia na paper.
GET  /quant/risk/factors         faktory ryzyka do neutralizacji (ustawienie konta `neutralize`) i domyślne
                                 ustawienia research.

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
from .quant import execution, formula, registry, risk, wiring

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


async def get_registry():
    return wiring.registry_service(await get_db())


def _now() -> int:
    return int(time.time() * 1000)


def _actor(user) -> str:
    return f"admin:{getattr(user, 'username', None) or getattr(user, 'user_id', None) or 'unknown'}"


def _enqueue(task_name: str, **kwargs) -> str:
    from .celery_tasks import quant_tasks

    task, queue = {"sync": (quant_tasks.quant_market_data_sync_task, "sync_queue"),
                   "universe": (quant_tasks.quant_universe_rebuild_task, "sync_queue"),
                   "research": (quant_tasks.quant_research_run_task, "analysis_queue"),
                   "backtest": (quant_tasks.quant_formula_backtest_task, "analysis_queue"),
                   "manual": (quant_tasks.quant_manual_formula_task, "analysis_queue"),
                   "promote": (quant_tasks.quant_registry_promote_task, "analysis_queue"),
                   "generate": (quant_tasks.quant_generate_task, "analysis_queue"),
                   "rebalance": (quant_tasks.quant_rebalance_task, "analysis_queue"),
                   "monitor": (quant_tasks.quant_monitor_task, "analysis_queue")}[task_name]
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


@router.post("/formulas", status_code=202)
async def add_formula(body: BacktestIn, current_user: AuthUser = Depends(require_admin)):
    try:
        compiled = formula.compile_formula(body.formula)
    except formula.FormulaError as e:
        raise HTTPException(status_code=422, detail=e.as_dict())
    task_id = await asyncio.to_thread(_enqueue, "manual", formula=body.formula, hypothesis=body.hypothesis,
                                      actor=_actor(current_user))
    return {"task_id": task_id, "fingerprint": compiled.fingerprint, "canonical": compiled.canonical}


@router.get("/formulas")
async def formulas(status: Optional[str] = Query(default=None, description="np. validated,paper,live"),
                   limit: int = Query(default=100, ge=1, le=1000), offset: int = Query(default=0, ge=0),
                   service=Depends(get_registry)):
    statuses = [s for s in status.split(",") if s] if status else None
    rows = await service.repo.list(statuses, limit, offset)
    return {"formulas": [f.as_dict() for f in rows]}


@router.get("/formulas/{formula_id}")
async def formula_details(formula_id: int, service=Depends(get_registry), research=Depends(get_research)):
    f = await service.repo.get(formula_id)
    if f is None:
        raise HTTPException(status_code=404, detail="formula not found")
    return {**f.as_dict(), "backtests": await research.repo.backtests(f.formula_hash),
            "min_paper_days": service.settings.min_paper_days}


@router.get("/formulas/{formula_id}/trace")
async def formula_trace(formula_id: int, service=Depends(get_registry)):
    try:
        return await service.trace(formula_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


async def _decide(action, *args):
    try:
        return (await action(*args)).as_dict()
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except registry.RegistryError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/formulas/{formula_id}/promote")
async def promote_formula(formula_id: int, current_user: AuthUser = Depends(require_admin),
                          service=Depends(get_registry)):
    """paper -> live: jedyna ręczna promocja (min. 30 dni na paper, wolny slot live)."""
    return await _decide(service.promote_live, formula_id, _actor(current_user), _now())


class RetireIn(BaseModel):
    reason: str = Field(default="", max_length=500)


@router.post("/formulas/{formula_id}/retire")
async def retire_formula(formula_id: int, body: RetireIn, current_user: AuthUser = Depends(require_admin),
                         service=Depends(get_registry)):
    return await _decide(service.retire, formula_id, _actor(current_user), body.reason, _now())


@router.get("/generator/context")
async def generator_context(current_user: AuthUser = Depends(require_admin), db=Depends(get_db)):
    """Podgląd promptu, który dostałby LLM teraz (bez wywołania, bez kosztu)."""
    service = wiring.generator_service(db, with_llm=False)
    ctx = await service.context(_now())
    return {"system": ctx.system, "prompt": ctx.prompt, "context_hash": ctx.context_hash,
            "known_hashes": list(ctx.known_hashes), "stats": ctx.stats,
            "settings": {k: v for k, v in service.settings.__dict__.items()}}


@router.post("/generator/run", status_code=202)
async def run_generator(current_user: AuthUser = Depends(require_admin)):
    """Przebieg generatora teraz (kosztuje - limit QUANT_LLM_DAILY_BUDGET_USD na dobę)."""
    return {"task_id": await asyncio.to_thread(_enqueue, "generate")}


@router.post("/registry/promote", status_code=202)
async def run_promotion(current_user: AuthUser = Depends(require_admin)):
    """Przebieg promocji teraz (normalnie codziennie 01:30 UTC)."""
    return {"task_id": await asyncio.to_thread(_enqueue, "promote")}


# ─────────── F4: konta wzorów, rebalans, monitor ───────────

async def get_execution():
    return wiring.execution_service(await get_db())


async def get_monitor():
    return wiring.monitor_service(await get_db())


class FormulaAccountIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    starting_equity: float = Field(default=10_000.0, gt=0, le=1e9)
    exchange: str = Field(default="paper", description="paper | binance_futures_testnet "
                                                       "(| binance_futures z QUANT_ALLOW_MAINNET)")
    settings: dict = Field(default_factory=dict, description="PortfolioSettings + ExecutionSettings + "
                                                             "formula_statuses; brakujące = domyślne")


async def _exchange_balance(exchange: str) -> float:
    from .trading import binance_futures
    return await binance_futures.from_env(exchange).balance()


@router.post("/accounts", status_code=201)
async def create_formula_account(body: FormulaAccountIn, current_user: AuthUser = Depends(require_admin),
                                 db=Depends(get_db)):
    """Konto strategy='formula' - handluje portfelem aktywnych wzorów (rebalans 00:05 UTC). Na giełdzie
    kapitał startowy = saldo portfela, a klucz API giełdy nie może być używany przez inne aktywne konto
    (pozycja netto na symbolu jest wspólna)."""
    try:
        settings = execution.FormulaAccountSettings.from_dict(body.settings)
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e))
    unknown = set(body.settings) - set(settings.as_dict())
    if unknown:
        raise HTTPException(status_code=422, detail=f"unknown settings: {sorted(unknown)}")
    if not 1 <= settings.execution.leverage <= 5:
        raise HTTPException(status_code=422, detail="leverage must be between 1 and 5")
    if body.exchange not in wiring.formula_exchanges():
        raise HTTPException(status_code=422, detail=f"exchange {body.exchange} is not enabled for formula accounts")
    table = db.get_factory().get_trading_table()
    starting_equity = body.starting_equity
    if body.exchange != "paper":
        others = [a for a in await table.list_accounts(enabled_only=True) if a["exchange"] == body.exchange]
        if others:
            raise HTTPException(status_code=409, detail=f"{body.exchange} is already used by account "
                                                        f"#{others[0]['id']} - formula accounts need their own key")
        try:
            starting_equity = await _exchange_balance(body.exchange)
        except Exception as e:
            raise HTTPException(status_code=422, detail=f"{body.exchange}: {e}")
        if not starting_equity > 0:
            raise HTTPException(status_code=422, detail=f"{body.exchange}: wallet balance is zero")
    try:
        account = await table.create_account(body.name, body.exchange, starting_equity, "touch",
                                             settings.as_dict(), {}, strategy="formula")
    except Exception as e:
        if "unique" in str(e).lower():
            raise HTTPException(status_code=409, detail="account name already exists")
        raise
    await table.log_event(account["id"], "account_created", f"konto wzorów utworzone przez {_actor(current_user)}")
    return account


@router.get("/risk/factors")
async def risk_factors():
    """Faktory, które można neutralizować (ustawienie konta `neutralize`), i co neutralizuje sito / monitor."""
    from .quant.research.settings import ResearchSettings
    return {"factors": [{"name": f.name, "doc": f.doc} for f in risk.FACTORS.values()],
            "default": list(risk.RiskSettings.factors),
            "research": list(ResearchSettings.from_env().neutralize)}


@router.get("/accounts")
async def formula_accounts(service=Depends(get_execution)):
    accounts = await service.accounts.formula_accounts(enabled_only=False)
    return {"accounts": [await service.account_view(a["id"]) for a in accounts]}


@router.get("/accounts/{account_id}")
async def formula_account(account_id: int, service=Depends(get_execution)):
    view = await service.account_view(account_id)
    if view is None:
        raise HTTPException(status_code=404, detail="formula account not found")
    return view


@router.get("/accounts/{account_id}/rebalances")
async def formula_account_rebalances(account_id: int, limit: int = Query(default=30, ge=1, le=500),
                                     offset: int = Query(default=0, ge=0), service=Depends(get_execution)):
    return {"rebalances": await service.history(account_id, limit, offset)}


@router.get("/accounts/{account_id}/tracking")
async def formula_account_tracking(account_id: int, limit: int = Query(default=90, ge=2, le=1000),
                                   service=Depends(get_execution)):
    """Konto vs model: wynik wag docelowych vs faktyczna zmiana kapitału, okres po okresie."""
    return await service.tracking(account_id, limit)


@router.get("/accounts/{account_id}/fills")
async def formula_account_fills(account_id: int, limit: int = Query(default=100, ge=1, le=1000),
                                offset: int = Query(default=0, ge=0), service=Depends(get_execution)):
    return {"fills": await service.repo.fills(account_id, limit, offset)}


@router.post("/rebalance", status_code=202)
async def run_rebalance(current_user: AuthUser = Depends(require_admin)):
    """Rebalans kont wzorów teraz (normalnie 00:05 UTC); drugi przebieg w tym samym slocie nic nie robi."""
    return {"task_id": await asyncio.to_thread(_enqueue, "rebalance")}


@router.post("/monitor", status_code=202)
async def run_monitor(current_user: AuthUser = Depends(require_admin)):
    """Monitor wzorów teraz (normalnie 00:30 UTC): dzienne IC, reguły emerytury, alerty."""
    return {"task_id": await asyncio.to_thread(_enqueue, "monitor")}


@router.get("/monitor/report")
async def monitor_report(include_retired: bool = False, service=Depends(get_monitor)):
    """Realne IC (paper / live) vs backtest DEV / VALIDATION / HOLDOUT per wzór."""
    return await service.report(include_retired)


@router.get("/formulas/{formula_id}/daily")
async def formula_daily(formula_id: int, service=Depends(get_monitor)):
    return {"formula_id": formula_id, "days": await service.daily(formula_id)}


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
