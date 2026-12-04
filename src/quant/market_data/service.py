"""
Przypadki użycia market_data: synchronizacja (kontrakty -> świece -> funding), przeliczenie uniwersum,
panel dla wzorów.

Synchronizacja jest przyrostowa i idempotentna: każdy kontrakt dociąga dane od ostatniej zapisanej świecy
(albo od początku backfillu), zapis to upsert. Jeden przebieg ma budżet zapytań - pierwszy backfill
3 lat rozkłada się na kilka godzinnych przebiegów, a kontrakty aktualne (1 zapytanie) idą zawsze
pierwsze, więc backfill nowych nie opóźnia bieżących danych.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from .domain import DAY_MS, HOUR_MS, STABLE_BASES, MarketDataError, RateLimited, last_closed_open_time
from .panel import Panel, build_panel
from .ports import MarketClient, MarketDataRepository
from .settings import MarketDataSettings
from .universe import select_members, snapshot_times, window_bounds

logger = logging.getLogger(__name__)

Sleep = Callable[[float], Awaitable[None]]
# Funding bywa rozliczany co 1h-8h; ostatnia stawka sprzed zakresu panelu jest potrzebna do forward-fill.
FUNDING_LOOKBEHIND_MS = DAY_MS


class BudgetExhausted(Exception):
    pass


@dataclass
class SyncReport:
    contracts: int = 0
    tracked: int = 0
    newly_tracked: List[str] = field(default_factory=list)
    requests: int = 0
    bars: int = 0
    funding: int = 0
    symbols_done: int = 0
    symbols_pending: int = 0
    stopped: Optional[str] = None          # budget | rate_limited | error: ...
    errors: Dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


class MarketDataService:
    def __init__(self, client: MarketClient, repo: MarketDataRepository, settings: MarketDataSettings,
                 sleep: Sleep = asyncio.sleep):
        self.client = client
        self.repo = repo
        self.settings = settings
        self.sleep = sleep
        self._requests = 0

    # ─────────── budżet zapytań ───────────

    async def _call(self, coro_fn, *args):
        if self._requests >= self.settings.max_requests_per_run:
            raise BudgetExhausted()
        if self._requests and self.settings.request_pause_s:
            await self.sleep(self.settings.request_pause_s)
        self._requests += 1
        return await coro_fn(*args)

    # ─────────── synchronizacja ───────────

    async def sync(self, now_ms: int) -> SyncReport:
        """Pełny przebieg godzinny: katalog kontraktów, świece, funding."""
        self._requests = 0
        report = SyncReport()
        try:
            await self._refresh_contracts(report)
            symbols = await self.repo.tracked_symbols()
            await self._sync_bars(symbols, now_ms, report)
            await self._sync_funding(symbols, now_ms, report)
        except BudgetExhausted:
            report.stopped = "budget"
        except RateLimited as e:
            report.stopped = "rate_limited"
            logger.warning(f"Quant market data: limit zapytań Binance ({e}) - dokończy następny przebieg")
        report.requests = self._requests
        return report

    async def _refresh_contracts(self, report: SyncReport) -> None:
        contracts = await self._call(self.client.perpetual_contracts, self.settings.quote)
        volumes = await self._call(self.client.quote_volumes_24h)
        await self.repo.upsert_contracts(contracts)
        candidates = sorted(
            (c for c in contracts if c.status == "TRADING" and c.base not in STABLE_BASES),
            key=lambda c: (-volumes.get(c.symbol, 0.0), c.symbol),
        )[: self.settings.tracked_symbols]
        already = set(await self.repo.tracked_symbols())
        new = [c.symbol for c in candidates if c.symbol not in already]
        # Raz śledzony kontrakt zostaje śledzony (ciągłość historii); synchronizacja pomija tylko
        # kontrakty, które przestały być TRADING.
        if new:
            await self.repo.set_tracked(new)
        report.contracts = len(contracts)
        report.newly_tracked = new
        report.tracked = len(already | set(new))

    async def _sync_bars(self, symbols: Sequence[str], now_ms: int, report: SyncReport) -> None:
        end = last_closed_open_time(now_ms)
        backfill_start = end - self.settings.backfill_days * DAY_MS
        last = await self.repo.last_bar_times()
        # Najpierw kontrakty najbardziej aktualne (zwykle 1 zapytanie), backfill nowych na końcu budżetu.
        order = sorted(symbols, key=lambda s: (s not in last, -last.get(s, 0), s))
        for i, symbol in enumerate(order):
            start = last[symbol] + HOUR_MS if symbol in last else backfill_start
            try:
                await self._sync_symbol_bars(symbol, start, end, report)
            except (BudgetExhausted, RateLimited):
                report.symbols_pending = len(order) - i
                raise
            except MarketDataError as e:
                report.errors[symbol] = str(e)
                logger.error(f"Quant market data: świece {symbol}: {e}")
                continue
            report.symbols_done += 1

    async def _sync_symbol_bars(self, symbol: str, start: int, end: int, report: SyncReport) -> None:
        limit = 1000
        while start <= end:
            page = await self._call(self.client.klines, symbol, start, end, limit)
            page = [b for b in page if start <= b.open_time <= end]
            if not page:
                return
            await self.repo.upsert_bars(page)
            report.bars += len(page)
            start = max(b.open_time for b in page) + HOUR_MS
            if len(page) < limit:
                return

    async def _sync_funding(self, symbols: Sequence[str], now_ms: int, report: SyncReport) -> None:
        backfill_start = now_ms - self.settings.backfill_days * DAY_MS
        last = await self.repo.last_funding_times()
        limit = 1000
        for symbol in sorted(symbols, key=lambda s: (s not in last, -last.get(s, 0), s)):
            start = last[symbol] + 1 if symbol in last else backfill_start
            while start <= now_ms:
                try:
                    page = await self._call(self.client.funding_rates, symbol, start, now_ms, limit)
                except RateLimited:
                    raise
                except MarketDataError as e:
                    report.errors[f"{symbol}:funding"] = str(e)
                    logger.error(f"Quant market data: funding {symbol}: {e}")
                    break
                page = [f for f in page if start <= f.funding_time <= now_ms]
                if not page:
                    break
                await self.repo.upsert_funding(page)
                report.funding += len(page)
                start = max(f.funding_time for f in page) + 1
                if len(page) < limit:
                    break

    # ─────────── uniwersum ───────────

    async def rebuild_universe(self, now_ms: int) -> Dict[str, Any]:
        """Snapshoty uniwersum dla wszystkich miesięcy z danymi. Deterministyczne i idempotentne:
        przeliczenie od zera daje ten sam wynik, a doładowana historia od razu poprawia stare miesiące."""
        first = await self.repo.first_bar_time()
        if first is None:
            await self.repo.replace_universe([])
            return {"snapshots": 0, "members": 0}
        stable = {c.symbol for c in await self.repo.contracts() if c.base in STABLE_BASES}
        window_hours = self.settings.universe_lookback_days * 24
        members = []
        for t in snapshot_times(first, now_ms):
            stats = await self.repo.quote_volume_stats(*window_bounds(t, self.settings.universe_lookback_days))
            members.extend(select_members(t, stats, self.settings.universe_size, window_hours,
                                          self.settings.universe_min_coverage, excluded=stable))
        await self.repo.replace_universe(members)
        snapshots = sorted({m.snapshot_time for m in members})
        return {"snapshots": len(snapshots), "members": len(members),
                "latest": snapshots[-1] if snapshots else None}

    async def universe_at(self, at_ms: int) -> List[Dict[str, Any]]:
        snaps = await self.repo.universe_snapshots(at_ms, at_ms)
        latest = max((m.snapshot_time for m in snaps), default=None)
        return [m.__dict__ for m in snaps if m.snapshot_time == latest]

    # ─────────── panel ───────────

    async def first_bar_time(self) -> Optional[int]:
        return await self.repo.first_bar_time()

    async def panel(self, start: int, end: int, symbols: Optional[Sequence[str]] = None) -> Panel:
        """Panel T x N; domyślnie kolumny = wszystkie kontrakty, które były w uniwersum w [start, end]."""
        snapshots = await self.repo.universe_snapshots(start, end)
        if symbols is None:
            symbols = sorted({m.symbol for m in snapshots})
        bars = await self.repo.bars(symbols, start, end)
        funding = await self.repo.funding(symbols, start - FUNDING_LOOKBEHIND_MS, end + HOUR_MS)
        return build_panel(start, end, symbols, bars, funding, snapshots)
