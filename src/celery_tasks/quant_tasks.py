"""
Celery Tasks - Quant (docs/design/quant-formula-engine.md)

market_data_sync  - co godzinę: katalog kontraktów, świece 1h i funding z Binance USDT-M Futures
                    (proces _run_quant_market_data_sync albo POST /quant/market-data/sync)
universe_rebuild  - codziennie: snapshoty uniwersum na początek każdego miesiąca
                    (proces _run_quant_universe_rebuild albo POST /quant/universe/rebuild)

Kolejka sync_queue: to głównie I/O. Backtesty (F2) dostaną osobną kolejkę quant_queue.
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


async def _with_service(fn):
    db = DatabaseFacade().get_database_postgresql()
    await db.init_db()
    try:
        return await fn(wiring.market_data_service(db))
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
