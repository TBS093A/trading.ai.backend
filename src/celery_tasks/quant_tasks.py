"""
Celery Tasks - Quant (docs/design/quant-formula-engine.md)

market_data_sync  - co godzinę: katalog kontraktów, świece 1h i funding z Binance USDT-M Futures
                    (proces _run_quant_market_data_sync albo POST /quant/market-data/sync)
universe_rebuild  - codziennie: snapshoty uniwersum na początek każdego miesiąca
                    (proces _run_quant_universe_rebuild albo POST /quant/universe/rebuild)

research_run      - przebieg sita: 15 wzorów ręcznych albo n losowych (POST /quant/research/runs)
formula_backtest  - backtest jednego wzoru na żądanie (POST /quant/formulas/backtest), bez rejestru
manual_formula    - wzór admina przez to samo sito, wynik w rejestrze (POST /quant/formulas)
generate          - codziennie 01:00: LLM + grupa kontrolna (proces _run_quant_generate, domyślnie wyłączony)
registry_promote  - codziennie 01:30: validated -> paper (proces _run_quant_promote)
rebalance         - codziennie 00:05: rebalans kont strategy='formula' (proces _run_quant_rebalance)
monitor           - codziennie 00:30: realne IC wzorów, reguły emerytury (proces _run_quant_monitor)
                    oba na końcu wysyłają alerty z quant_outbox (QUANT_ALERT_EMAILS + SMTP_*)

Kolejki: market data na sync_queue (głównie I/O); research na analysis_queue (CPU, numpy - jak fit modeli
harmonicznych). Osobna quant_queue dopiero, gdy research zacznie blokować analizy (zmiana w k8s).
"""

import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional

from ..controller_rest_celery_worker import celery
from ..db.database_facade import DatabaseFacade
from ..quant import wiring
from .utils import run_async_task_safely

logger = logging.getLogger(__name__)


async def _with_service(fn, build=wiring.market_data_service):
    db = DatabaseFacade().get_database_postgresql()
    await db.init_db()
    try:
        return await fn(build(db))
    finally:
        await db.close_db()


@celery.task(bind=True, name='quant_tasks.market_data_sync')
def quant_market_data_sync_task(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
    now = now_ms or int(time.time() * 1000)
    start = datetime.now()

    async def run(service):
        return (await service.sync(now)).as_dict()

    report = run_async_task_safely(_with_service, run)
    logger.info(f"📈 quant market data: {report['bars']} świec, {report['funding']} stawek fundingu, "
                f"{report['requests']} zapytań, zatrzymanie: {report['stopped']} (ID: {self.request.id})")
    return {'success': not report['errors'], 'task_id': self.request.id, 'report': report,
            'duration': str(datetime.now() - start)}


@celery.task(bind=True, name='quant_tasks.universe_rebuild')
def quant_universe_rebuild_task(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
    now = now_ms or int(time.time() * 1000)

    async def run(service):
        return await service.rebuild_universe(now)

    report = run_async_task_safely(_with_service, run)
    logger.info(f"🌐 quant universe: {report['snapshots']} snapshotów, {report['members']} wpisów "
                f"(ID: {self.request.id})")
    return {'success': True, 'task_id': self.request.id, 'report': report}


@celery.task(bind=True, name='quant_tasks.research_run')
def quant_research_run_task(self, generator: str = "baseline", n: Optional[int] = None,
                            seed: Optional[int] = None, now_ms: Optional[int] = None) -> Dict[str, Any]:
    now = now_ms or int(time.time() * 1000)
    start = datetime.now()

    async def run(service):
        return await service.run(generator, now, n=n, seed=seed)

    report = run_async_task_safely(_with_service, run, wiring.research_service)
    logger.info(f"🔬 quant research {generator}: {report['candidates']} kandydatów, "
                f"{report['validated']} przeszło sito, odrzuceni: {report['rejected_at']} (ID: {self.request.id})")
    return {'success': True, 'task_id': self.request.id, 'run_id': report['run_id'],
            'validated': report['validated'], 'rejected_at': report['rejected_at'],
            'duration': str(datetime.now() - start)}


@celery.task(bind=True, name='quant_tasks.formula_backtest')
def quant_formula_backtest_task(self, formula: str, hypothesis: str = "",
                                now_ms: Optional[int] = None) -> Dict[str, Any]:
    now = now_ms or int(time.time() * 1000)

    async def run(service):
        return await service.backtest_formula(formula, now, hypothesis)

    result = run_async_task_safely(_with_service, run, wiring.research_service)
    logger.info(f"🔬 quant backtest {result['fingerprint']}: {result['outcome']} na etapie {result['stage']} "
                f"(ID: {self.request.id})")
    return {'success': True, 'task_id': self.request.id, 'result': result}


@celery.task(bind=True, name='quant_tasks.manual_formula')
def quant_manual_formula_task(self, formula: str, hypothesis: str = "", actor: str = "admin",
                              now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Wzór dodany ręcznie przez admina: to samo sito, ale wynik trafia do rejestru (generator 'manual')."""
    now = now_ms or int(time.time() * 1000)

    async def run(service):
        return await service.backtest_formula(formula, now, hypothesis, generator="manual")

    result = run_async_task_safely(_with_service, run, wiring.research_service)
    logger.info(f"🔬 quant manual formula od {actor}: {result['outcome']} na etapie {result['stage']} "
                f"(ID: {self.request.id})")
    return {'success': True, 'task_id': self.request.id, 'result': result}


@celery.task(bind=True, name='quant_tasks.generate')
def quant_generate_task(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Codziennie (_run_quant_generate): propozycje LLM-a + grupa kontrolna z generatora losowego."""
    now = now_ms or int(time.time() * 1000)

    async def run(service):
        return await service.generate(now)

    report = run_async_task_safely(_with_service, run, wiring.generator_service)
    if report.get("error"):
        logger.error(f"🤖 quant generator: {report['error']} (ID: {self.request.id})")
    else:
        logger.info(f"🤖 quant generator: {report['candidates']} propozycji, {report['validated']} przeszło sito, "
                    f"koszt ${report['cost_usd']:.4f} (ID: {self.request.id})")
    return {'success': not report.get("error"), 'task_id': self.request.id, 'report': report}


@celery.task(bind=True, name='quant_tasks.registry_promote')
def quant_registry_promote_task(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Codziennie (_run_quant_promote): validated -> paper albo rejected / expired."""
    now = now_ms or int(time.time() * 1000)

    async def run(service):
        return await service.promote(now)

    report = run_async_task_safely(_with_service, run, wiring.registry_service)
    logger.info(f"🏁 quant promotion: promowane {report['promoted']}, odrzucone {len(report['rejected'])}, "
                f"wygasłe {report['expired']}, czeka {len(report['waiting'])} (ID: {self.request.id})")
    return {'success': True, 'task_id': self.request.id, 'report': report}


async def _dispatch_alerts(db, now: int) -> dict:
    try:
        return await wiring.alert_dispatcher(db).dispatch(now)
    except Exception as e:                                  # alert nie może wywrócić przebiegu
        logger.error(f"quant alerts: {e}", exc_info=True)
        return {"error": str(e)}


async def _with_db(fn):
    db = DatabaseFacade().get_database_postgresql()
    await db.init_db()
    try:
        return await fn(db)
    finally:
        await db.close_db()


@celery.task(bind=True, name='quant_tasks.rebalance')
def quant_rebalance_task(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
    now = now_ms or int(time.time() * 1000)

    async def run(db):
        report = await wiring.execution_service(db).rebalance_all(now)
        report["alerts"] = await _dispatch_alerts(db, now)
        return report

    report = run_async_task_safely(_with_db, run)
    statuses = {k: v.get("status") for k, v in report["results"].items()}
    logger.info(f"⚖️ quant rebalance: {report['accounts']} kont, {statuses} (ID: {self.request.id})")
    return {'success': True, 'task_id': self.request.id, 'report': report}


@celery.task(bind=True, name='quant_tasks.monitor')
def quant_monitor_task(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
    now = now_ms or int(time.time() * 1000)

    async def run(db):
        report = await wiring.monitor_service(db).run(now)
        report["alerts"] = await _dispatch_alerts(db, now)
        return report

    report = run_async_task_safely(_with_db, run)
    logger.info(f"🩺 quant monitor: {report['formulas']} wzorów, emerytura {len(report['retired'])}, "
                f"sugestie live {len(report['suggested'])} (ID: {self.request.id})")
    return {'success': True, 'task_id': self.request.id, 'report': report}
