"""
Monitor aktywnych wzorów (sekcja 12 projektu), codziennie 00:30 UTC.

1. Dla każdego wzoru paper / live: backtest na panelu z ostatnich lookback_days; dni od wejścia na paper
   (pierwszy zapisany dzień albo status_changed_at) to wynik "na żywo" - dane, których selekcja nie
   widziała. Zapis do quant_formula_daily: IC, rank IC, net (samodzielny wynik wzoru po kosztach), obrót.
2. Reguły emerytury (rules.py). Paper -> retired automatycznie; live -> alert formula.retire_suggested
   (decyzja admina).
3. report(): realne IC vs backtest (DEV / VALIDATION / HOLDOUT) per wzór - cel fazy F4.

icirs() to port AlphaSource dla execution: wagi wzorów w portfelu ~ ICIR z paper.
"""

import logging
import math
from typing import Any, Dict, List, Optional, Protocol, Sequence

import numpy as np

from ..formula import compile_formula, evaluate
from ..registry.domain import ACTIVE, LIVE, PAPER
from ..risk import ExposureCache
from ..research.backtest import (HOUR_MS, BacktestSettings, market_column, rebalance_rows, run_backtest,
                                 score_correlation)
from .rules import (MonitorSettings, correlation_victims, drawdown_rule, ic_rule, max_drawdown, realized_icir)

logger = logging.getLogger(__name__)

DAY_MS = 24 * HOUR_MS
ACTOR = "monitor"
REPORT_KEYS = ("rank_ic_mean", "ic_mean", "sharpe_net", "icir", "n_periods")


class MonitorRepository(Protocol):
    async def upsert_daily(self, formula_id: int, rows: Sequence[Dict[str, Any]]) -> None: ...

    async def daily(self, formula_id: int, since: Optional[int] = None) -> List[Dict[str, Any]]: ...

    async def first_day(self, formula_id: int) -> Optional[int]: ...


def _f(x) -> Optional[float]:
    return None if x is None or not x == x or math.isinf(x) else float(x)


class MonitorService:
    def __init__(self, panels, registry, repo: MonitorRepository, backtest: BacktestSettings,
                 settings: MonitorSettings = MonitorSettings(), outbox=None):
        self.panels = panels
        self.registry = registry          # RegistryService (repo + retire)
        self.repo = repo
        self.backtest = backtest
        self.settings = settings
        self.outbox = outbox

    async def run(self, now_ms: int) -> Dict[str, Any]:
        s = self.settings
        actives = await self.registry.repo.list(list(ACTIVE), 100, 0)
        if not actives:
            return {"formulas": 0, "retired": [], "suggested": []}
        compiled = {}
        for f in actives:
            try:
                compiled[f.id] = compile_formula(f.formula)
            except Exception as e:
                logger.error(f"Quant monitor: wzór #{f.id} nie kompiluje się: {e}")
        warmup = max((c.complexity.warmup for c in compiled.values()), default=0)
        end = now_ms - now_ms % HOUR_MS - HOUR_MS
        panel = await self.panels.panel(end - (s.lookback_days * 24 + warmup) * HOUR_MS, end)
        if not len(panel.symbols):
            return {"formulas": len(actives), "retired": [], "suggested": [], "error": "empty universe"}

        scores, reasons, updated = {}, {}, {}
        exposures = ExposureCache(panel, self.backtest.risk)       # wspólne dla wszystkich aktywnych wzorów
        for f in actives:
            if f.id not in compiled:
                continue
            score = evaluate(compiled[f.id].node, panel)
            scores[f.id] = score
            result = run_backtest(score, panel, self.backtest, market_column(panel.symbols), exposures)
            since = await self.repo.first_day(f.id) or f.status_changed_at
            live = result.times >= since
            rows = [{"day": int(result.times[i]), "ic": _f(result.ic[i]), "rank_ic": _f(result.rank_ic[i]),
                     "net": _f(result.net[i]), "turnover": _f(result.turnover[i])} for i in np.flatnonzero(live)]
            await self.repo.upsert_daily(f.id, rows)
            updated[f.id] = len(rows)
            before = result.net[~live][-365:]
            sigma = float(np.nanstd(before)) if len(before) >= s.sigma_min_days else None

            daily = await self.repo.daily(f.id)
            rank_ics = [d["rank_ic"] for d in daily]
            nets = [d["net"] or 0.0 for d in daily]
            reason = ic_rule(rank_ics, s) or drawdown_rule(nets, sigma, s)
            if reason:
                reasons[f.id] = reason

        rows_corr = rebalance_rows(panel.times, self.backtest)[-s.corr_window_days:]
        ids = sorted(scores)
        correlations = {(a, b): score_correlation(scores[a], scores[b], rows_corr)
                        for i, a in enumerate(ids) for b in ids[i + 1:]}
        for fid, reason in correlation_victims(correlations, {f.id: f.score for f in actives},
                                               s.max_corr).items():
            reasons.setdefault(fid, reason)

        retired, suggested = [], []
        by_id = {f.id: f for f in actives}
        for fid, reason in reasons.items():
            f = by_id[fid]
            if f.status == PAPER:
                try:
                    await self.registry.retire(fid, ACTOR, reason, now_ms)
                    retired.append({"id": fid, "reason": reason})
                except Exception as e:
                    logger.error(f"Quant monitor: emerytura #{fid} nie powiodła się: {e}")
            elif f.status == LIVE:
                alert = self.outbox is not None and await self._suggestion_due(fid, now_ms)
                suggested.append({"id": fid, "reason": reason, "alerted": alert})
                if alert:
                    await self.outbox.publish("formula.retire_suggested", {
                        "formula_id": fid, "formula_hash": f.formula_hash, "formula": f.formula,
                        "reason": reason}, now_ms)
        logger.info(f"Quant monitor: {len(actives)} wzorów, emerytura {len(retired)}, sugestie {len(suggested)}")
        return {"formulas": len(actives), "days_updated": updated, "retired": retired, "suggested": suggested,
                "correlations": {f"{a}-{b}": _f(c) for (a, b), c in correlations.items()}}

    async def _suggestion_due(self, formula_id: int, now_ms: int) -> bool:
        """Sugestia emerytury live przypomina się co suggest_repeat_days, a nie przy każdym przebiegu."""
        last = await self.outbox.last_topic_at("formula.retire_suggested", formula_id)
        return last is None or now_ms - last >= self.settings.suggest_repeat_days * DAY_MS

    # ─────────── port AlphaSource (execution) ───────────

    async def icirs(self, formula_ids: Sequence[int]) -> Dict[int, Optional[float]]:
        out = {}
        for fid in formula_ids:
            daily = await self.repo.daily(fid)
            window = [d["rank_ic"] for d in daily][-self.settings.ic_window_days:]
            out[fid] = realized_icir(window, self.settings.icir_min_days)
        return out

    # ─────────── raport: realne IC vs backtest ───────────

    async def formula_report(self, f) -> Dict[str, Any]:
        daily = await self.repo.daily(f.id)
        rank_ics = [d["rank_ic"] for d in daily]
        ics = [d["ic"] for d in daily]
        nets = np.array([d["net"] or 0.0 for d in daily], dtype=float)
        rank = [x for x in rank_ics if x is not None]
        real = {
            "days": len(daily),
            "since": daily[0]["day"] if daily else None,
            "rank_ic_mean": _f(np.mean(rank)) if rank else None,
            "ic_mean": _f(np.mean([x for x in ics if x is not None])) if any(x is not None for x in ics) else None,
            "icir": realized_icir(rank_ics, 2),
            "total_return": _f(np.prod(1 + nets) - 1) if len(nets) else None,
            "sharpe_net": _f(nets.mean() / nets.std(ddof=1) * math.sqrt(365))
            if len(nets) > 2 and nets.std(ddof=1) > 0 else None,
            "max_drawdown": max_drawdown(nets) if len(nets) else None,
        }
        backtest = {p: {k: (f.metrics.get(p) or {}).get(k) for k in REPORT_KEYS}
                    for p in ("dev", "validation", "holdout")}
        dev_ic = backtest["dev"].get("rank_ic_mean")
        ratio = real["rank_ic_mean"] / dev_ic if real["rank_ic_mean"] is not None and dev_ic else None
        return {"id": f.id, "status": f.status, "formula": f.formula, "formula_hash": f.formula_hash,
                "status_changed_at": f.status_changed_at, "real": real, "backtest": backtest,
                "real_vs_dev_rank_ic": _f(ratio)}

    async def report(self, include_retired: bool = False) -> Dict[str, Any]:
        statuses = list(ACTIVE) + (["retired"] if include_retired else [])
        formulas = await self.registry.repo.list(statuses, 200, 0)
        items = [await self.formula_report(f) for f in formulas]
        with_days = [i for i in items if i["real"]["days"]]
        ratios = [i["real_vs_dev_rank_ic"] for i in with_days if i["real_vs_dev_rank_ic"] is not None]
        return {"formulas": items, "summary": {
            "formulas": len(items), "with_paper_days": len(with_days),
            "median_real_vs_dev_rank_ic": _f(float(np.median(ratios))) if ratios else None}}

    async def daily(self, formula_id: int) -> List[Dict[str, Any]]:
        return await self.repo.daily(formula_id)
