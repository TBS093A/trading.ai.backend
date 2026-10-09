"""
Celery Tasks - Analysis

Zadania Celery dla analiz technicznych i fundamentalnych:
- Analiza techniczna
- Analiza fundamentalna
- Równoległa analiza (tech + fundamental)

Autor: AI Assistant
"""

import logging
from typing import Dict, Any, Tuple, Optional, List
from datetime import datetime

from ..controller_rest_celery_worker import celery
from ..sync_technical_analysis import TechnicalAnalysis
from .utils import run_async_task_safely, wait_for_dependencies

logger = logging.getLogger(__name__)


@celery.task(bind=True, name='analysis_tasks.sync_technical_analysis')
def sync_technical_analysis_task(
    self, 
    limit: int = 50, 
    offset: int = 0, 
    test_mode: bool = False,
    custom_dependencies: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Zadanie Celery dla synchronizacji analiz technicznych.
    
    Args:
        limit: Limit rekordów do przetworzenia
        offset: Offset od którego zacząć
        test_mode: Czy uruchamiać w trybie testowym
        
    Returns:
        Dict[str, Any]: Wynik synchronizacji
    """
    try:
        logger.info(f"📈 Starting sync_technical_analysis task (ID: {self.request.id})")
        start_time = datetime.now()
        
        # Czekaj na zakończenie sync_exchanges (lub custom dependencies)
        wait_for_dependencies(
            default_dependencies=['sync_tasks.sync_exchanges'],
            custom_dependencies=custom_dependencies,
            task_label='sync_technical_analysis'
        )
        
        self.update_state(
            state='PROGRESS',
            meta={'stage': 'initializing', 'progress': 0, 'limit': limit, 'offset': offset}
        )
        
        technical_analysis = TechnicalAnalysis(test_mode=test_mode)
        
        self.update_state(
            state='PROGRESS',
            meta={'stage': 'running_technical_analysis', 'progress': 50}
        )
        
        # Uruchom synchronizację analiz technicznych
        result = run_async_task_safely(
            technical_analysis.sync_technical_analysis,
            limit=limit,
            offset=offset
        )
        
        end_time = datetime.now()
        duration = str(end_time - start_time)
        
        self.update_state(
            state='SUCCESS',
            meta={'stage': 'completed', 'progress': 100}
        )
        
        logger.info(f"✅ sync_technical_analysis task completed (ID: {self.request.id})")
        
        return {
            'success': result,
            'task_id': self.request.id,
            'duration': duration,
            'limit': limit,
            'offset': offset,
            'start_time': start_time.isoformat(),
            'end_time': end_time.isoformat(),
            'message': f'Technical analysis sync completed (processed {limit} records from offset {offset})'
        }
        
    except Exception as exc:
        logger.error(f"❌ sync_technical_analysis task failed (ID: {self.request.id}): {exc}")
        
        self.update_state(
            state='FAILURE',
            meta={'stage': 'error', 'error': str(exc)}
        )
        
        return {
            'success': False,
            'task_id': self.request.id,
            'error': str(exc),
            'message': f'Technical analysis sync failed: {exc}'
        }


@celery.task(bind=True, name='analysis_tasks.sync_bulk_assets_technical_analysis')
def sync_bulk_assets_technical_analysis_task(
    self, 
    asset_ids: List[int],
    test_mode: bool = False,
    custom_dependencies: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Zadanie Celery dla synchronizacji analizy technicznej wielu assetów (bulk).
    
    Args:
        asset_ids: Lista ID assetów do synchronizacji
        test_mode: Czy uruchamiać w trybie testowym
        custom_dependencies: Opcjonalne custom zależności dla zadania
        
    Returns:
        Dict[str, Any]: Wynik synchronizacji
    """
    try:
        assets_count = len(asset_ids) if asset_ids else 0
        logger.info(f"📈 Starting sync_bulk_assets_technical_analysis task for {assets_count} assets (IDs: {asset_ids}) (Task ID: {self.request.id})")
        start_time = datetime.now()
        
        # Czekaj na zakończenie sync_exchanges (lub custom dependencies)
        wait_for_dependencies(
            default_dependencies=['sync_tasks.sync_exchanges'],
            custom_dependencies=custom_dependencies,
            task_label='sync_bulk_assets_technical_analysis'
        )
        
        self.update_state(
            state='PROGRESS',
            meta={'stage': 'initializing', 'progress': 0, 'asset_ids': asset_ids, 'assets_count': assets_count}
        )
        
        technical_analysis = TechnicalAnalysis(test_mode=test_mode)
        
        self.update_state(
            state='PROGRESS',
            meta={'stage': 'running_technical_analysis', 'progress': 50, 'asset_ids': asset_ids, 'assets_count': assets_count}
        )
        
        # Uruchom synchronizację analizy technicznej dla listy assetów
        result = run_async_task_safely(
            technical_analysis.sync_technical_analysis,
            asset_ids=asset_ids
        )
        
        end_time = datetime.now()
        duration = str(end_time - start_time)
        
        self.update_state(
            state='SUCCESS',
            meta={'stage': 'completed', 'progress': 100, 'asset_ids': asset_ids, 'assets_count': assets_count}
        )
        
        logger.info(f"✅ sync_bulk_assets_technical_analysis task completed for {assets_count} assets (Task ID: {self.request.id})")
        
        return {
            'success': result,
            'task_id': self.request.id,
            'duration': duration,
            'asset_ids': asset_ids,
            'assets_count': assets_count,
            'start_time': start_time.isoformat(),
            'end_time': end_time.isoformat(),
            'message': f'Technical analysis sync completed for {assets_count} assets (IDs: {asset_ids})'
        }
        
    except Exception as exc:
        logger.error(f"❌ sync_bulk_assets_technical_analysis task failed for assets {asset_ids} (Task ID: {self.request.id}): {exc}")
        
        self.update_state(
            state='FAILURE',
            meta={'stage': 'error', 'error': str(exc), 'asset_ids': asset_ids}
        )
        
        return {
            'success': False,
            'task_id': self.request.id,
            'asset_ids': asset_ids,
            'error': str(exc),
            'message': f'Technical analysis sync failed for assets {asset_ids}: {exc}'
        }

@celery.task(bind=True, name='analysis_tasks.scan_harmonic_windows')
def scan_harmonic_windows_task(self, asset_id: int, interval: str, windows: List[List[int]]) -> Dict[str, Any]:
    """
    Liczy formacje harmoniczne w brakujących oknach zakresu z GET /harmonics/{asset_id}/{interval}
    i zapisuje wyniki oraz okna do bazy (trwały cache - src/harmonic_scan.py).

    Bez wait_for_dependencies: to odpowiedź na request użytkownika, nie część nocnego łańcucha.
    """
    logger.info(f"🔎 scan_harmonic_windows asset={asset_id} interval={interval} windows={windows} (ID: {self.request.id})")
    start = datetime.now()
    technical_analysis = TechnicalAnalysis()
    results = run_async_task_safely(
        technical_analysis.scan_harmonic_windows,
        asset_id=asset_id,
        interval=interval,
        windows=[tuple(w) for w in windows],
    )
    return {
        'success': True,
        'task_id': self.request.id,
        'asset_id': asset_id,
        'interval': interval,
        'windows': results,
        'duration': str(datetime.now() - start),
    }


@celery.task(bind=True, name='analysis_tasks.track_harmonic_setups')
def track_harmonic_setups_task(self, asset_id: int, interval: str, candles: int = 600,
                               source: str = 'replay') -> Dict[str, Any]:
    """
    Setupy XABCD i ich wyniki (src/harmonic_setups.py) dla jednego assetu i interwału.
    source='replay' - backfill historii (POST /harmonics/setups/backfill, dodanie śledzonego assetu);
    source='live' - co godzinę z procesu _run_harmonic_setups_tracking (zapisuje zdarzenia do alertów).
    """
    logger.info(f"📈 track_harmonic_setups asset={asset_id} interval={interval} candles={candles} "
                f"source={source} (ID: {self.request.id})")
    start = datetime.now()
    result = run_async_task_safely(
        TechnicalAnalysis().track_harmonic_setups,
        asset_id=asset_id, interval=interval, candles=candles, source=source,
    )
    # Brak świec = nic nie policzono (np. Yahoo bez historii) - widoczne w wyniku, nie "success".
    success = not (isinstance(result, dict) and result.get('no_klines'))
    if not success:
        logger.warning(f"track_harmonic_setups asset={asset_id} interval={interval} source={source}: 0 świec")
    return {'success': success, 'task_id': self.request.id, 'asset_id': asset_id, 'interval': interval,
            'result': result, 'duration': str(datetime.now() - start)}


@celery.task(bind=True, name='analysis_tasks.notify_harmonic_setup_events')
def notify_harmonic_setup_events_task(self) -> Dict[str, Any]:
    """Maile z oczekujących zdarzeń setupów (src/harmonic_alerts.py). Zlecane przez proces
    _run_harmonic_setups_tracking z opóźnieniem, po zadaniach śledzenia."""
    from ..config import config
    from ..db.database_facade import DatabaseFacade
    from .. import harmonic_alerts

    async def run() -> Dict[str, Any]:
        db = DatabaseFacade().get_database_postgresql()
        await db.init_db()
        try:
            return await harmonic_alerts.notify_pending(
                db, harmonic_alerts.SmtpSettings.from_config(config), app_url=harmonic_alerts.app_url_from_config(config)
            )
        finally:
            await db.close_db()

    return {'success': True, 'task_id': self.request.id, 'result': run_async_task_safely(run)}


@celery.task(bind=True, name='analysis_tasks.fit_strength_model')
def fit_strength_model_task(self) -> Dict[str, Any]:
    """Uczy model siły formacji na rozstrzygniętych setupach bieżącej serii (src/pattern_strength.py)."""
    from ..db.database_facade import DatabaseFacade
    from ..analysis_services import StrengthService

    async def run() -> Dict[str, Any]:
        db = DatabaseFacade().get_database_postgresql()
        await db.init_db()
        try:
            return await StrengthService(db).fit_and_activate()
        finally:
            await db.close_db()

    return {'success': True, 'task_id': self.request.id, 'result': run_async_task_safely(run)}


@celery.task(bind=True, name='analysis_tasks.run_variant_pair')
def run_variant_pair_task(self, report_id: int, asset_id: int, interval: str) -> Dict[str, Any]:
    """Jedna para (asset, interwał) raportu wariantów (src/setup_variants.py)."""
    from ..db.database_facade import DatabaseFacade
    from ..analysis_services import KlinesSource
    from ..analysis_services.variant_report_service import VariantReportService

    async def run() -> Dict[str, Any]:
        db = DatabaseFacade().get_database_postgresql()
        await db.init_db()
        try:
            source = KlinesSource(TechnicalAnalysis().api_facade, db.get_factory())
            return await VariantReportService(db, source).run_pair(report_id, asset_id, interval)
        finally:
            await db.close_db()

    return {'success': True, 'task_id': self.request.id, 'result': run_async_task_safely(run)}


@celery.task(bind=True, name='analysis_tasks.snapshot_trading_equity')
def snapshot_trading_equity_task(self) -> Dict[str, Any]:
    """Migawka kapitału kont tradingowych (gotówka + niezrealizowany wynik po ostatniej cenie)."""
    from ..db.database_facade import DatabaseFacade
    from ..trading.engine import TradingEngine

    async def run() -> Dict[str, Any]:
        db = DatabaseFacade().get_database_postgresql()
        await db.init_db()
        try:
            now_ms = int(datetime.now().timestamp() * 1000)
            return {'accounts': await TradingEngine(db).snapshot(now_ms)}
        finally:
            await db.close_db()

    return {'success': True, 'task_id': self.request.id, 'result': run_async_task_safely(run)}
