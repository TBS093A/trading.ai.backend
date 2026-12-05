"""
Przypadki użycia research: przebieg sita dla grupy kandydatów (baseline'y, generator losowy, później LLM)
i backtest pojedynczego wzoru na żądanie.

Każdy kandydat - także odrzucony na parserze i duplikat - zostaje zapisany w księdze prób. Panel kończy
się przed początkiem HOLDOUT: sito fizycznie nie ma tych danych.

Metryki VALIDATION są zapisywane i widoczne w API dla człowieka. Generator LLM (F4) dostaje z VALIDATION
tylko werdykt przeszedł / nie przeszedł - nigdy liczby (sekcja 7 projektu).
"""

import logging
from typing import Any, Collection, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..formula import compile_formula, evaluate
from .backtest import (ENGINE_VERSION, HOUR_MS, market_column, rebalance_rows, run_backtest,
                       score_correlation)
from .baselines import hand_written, random_candidates
from .metrics import core_metrics
from .ports import PanelSource, ResearchRepository, VerdictSink
from .protocol import walk_forward
from .settings import ResearchSettings
from .sieve import (BacktestStage, Candidate, DedupeStage, GateStage, ParseStage, Sieve, SieveContext, Verdict,
                    default_stages, first_universe_time, period_metrics)

logger = logging.getLogger(__name__)

GENERATORS = ("baseline", "random")
UNREGISTERED = ("adhoc",)          # backtest na żądanie użytkownika nie wprowadza wzoru do rejestru
EQUITY_POINTS = 400
SUMMARY_KEYS = ("sharpe_net", "rank_ic_mean", "icir", "ic_t_stat", "turnover", "coverage", "max_drawdown",
                "deflated_sharpe", "n_periods")


class NoData(Exception):
    pass


def equity_curve(times: np.ndarray, net: np.ndarray, points: int = EQUITY_POINTS) -> List[List[float]]:
    """[[t, kapitał], ...] przerzedzone do ~points punktów (ostatni punkt zawsze zostaje)."""
    if not len(net):
        return []
    equity = np.cumprod(1 + np.nan_to_num(net))
    step = max(1, int(np.ceil(len(net) / points)))
    idx = list(range(0, len(net), step))
    if idx[-1] != len(net) - 1:
        idx.append(len(net) - 1)
    return [[int(times[i]), round(float(equity[i]), 6)] for i in idx]


class ResearchService:
    def __init__(self, panels: PanelSource, repo: ResearchRepository, settings: ResearchSettings,
                 sink: Optional[VerdictSink] = None):
        self.panels = panels
        self.repo = repo
        self.settings = settings
        self.sink = sink

    # ─────────── kontekst sita ───────────

    async def _context(self, now_ms: int) -> SieveContext:
        first = await self.panels.first_bar_time()
        if first is None:
            raise NoData("no market data yet - run the quant market data sync first")
        periods = walk_forward(first, now_ms, self.settings.validation_days, self.settings.holdout_days)
        if periods.dev.end <= first:
            raise NoData("not enough history for the DEV period")
        # ostatnia świeca zamknięta przed początkiem HOLDOUT
        panel = await self.panels.panel(first, periods.holdout.start - HOUR_MS)
        if not len(panel.symbols):
            raise NoData("the universe is empty - run the universe rebuild first")
        return SieveContext(inputs=panel, periods=periods, settings=self.settings.backtest,
                            thresholds=self.settings.thresholds, **await self._ledgers(),
                            data_start=first_universe_time(panel))

    async def _ledgers(self) -> Dict[str, Any]:
        """Księga i dedupe tylko z bieżącej wersji silnika (wzór oceniony wyłącznie starszą wersją dostaje
        nową ocenę); N prób w deflated Sharpe - ze wszystkich wersji. Historia prób zostaje w bazie."""
        return {"ledger": dict(await self.repo.ledger(ENGINE_VERSION)),
                "history": set(await self.repo.trial_hashes())}

    # ─────────── przebieg ───────────

    def candidates(self, generator: str, n: Optional[int], seed: Optional[int]) -> List[Candidate]:
        if generator == "baseline":
            pairs = hand_written()
        elif generator == "random":
            pairs = random_candidates(min(n or 50, self.settings.max_candidates_per_run), seed)
        else:
            raise ValueError(f"unknown generator: {generator}")
        return [Candidate(formula=f, hypothesis=h) for h, f in pairs]

    async def run(self, generator: str, now_ms: int, n: Optional[int] = None,
                  seed: Optional[int] = None) -> Dict[str, Any]:
        """Przebieg sita dla wbudowanych generatorów (baseline, random)."""
        candidates = self.candidates(generator, n, seed)
        run_id = await self.repo.create_run(generator, now_ms, {"n": n, "seed": seed}, now_ms)
        return await self.evaluate_run(run_id, generator, candidates, now_ms)

    async def evaluate_run(self, run_id: int, generator: str, candidates: Sequence[Candidate],
                           now_ms: int) -> Dict[str, Any]:
        """Ocena kandydatów przebiegu, który utworzył wywołujący (tu albo moduł generator z metadanymi LLM-a).
        Baseline'y są oceniane zawsze od nowa (raport na bieżących danych; N liczy różne wzory, więc
        powtórka go nie zawyża); kandydaci generatorów - tylko nowe wzory (dedupe z całą księgą)."""
        try:
            ctx = await self._context(now_ms)
            stages = default_stages(self.settings.thresholds)
            if generator == "baseline":
                stages = [s for s in stages if not isinstance(s, DedupeStage)]
            else:
                ctx.seen = set(ctx.ledger)
            results = await self._evaluate(candidates, ctx, Sieve(stages), generator, run_id, now_ms)
        except Exception as e:
            await self.repo.finish_run(run_id, "failed", len(candidates), 0, 0, {}, str(e), now_ms)
            raise
        summary = self._summary(results, ctx)
        await self.repo.finish_run(run_id, "done", len(results),
                                   sum(1 for r in results if r["stage"] != "parse"),
                                   sum(1 for r in results if r["outcome"] == "validated"), summary, None, now_ms)
        return {"run_id": run_id, "generator": generator, **summary}

    async def backtest_formula(self, formula: str, now_ms: int, hypothesis: str = "",
                               generator: str = "adhoc") -> Dict[str, Any]:
        """Backtest jednego wzoru: pełne sito bez dedupe, zapis w księdze prób. 'adhoc' (każdy użytkownik)
        nie trafia do rejestru; 'manual' (admin, POST /quant/formulas) - trafia."""
        ctx = await self._context(now_ms)
        sieve = Sieve([ParseStage(), BacktestStage()] + [s for s in default_stages(self.settings.thresholds)
                                                          if isinstance(s, GateStage)])
        results = await self._evaluate([Candidate(formula=formula, hypothesis=hypothesis)], ctx, sieve, generator,
                                       None, now_ms)
        return {**results[0], "periods": {p.name: p.as_dict() for p in (ctx.periods.dev, ctx.periods.validation)}}

    async def _evaluate(self, candidates: Sequence[Candidate], ctx: SieveContext, sieve: Sieve,
                        generator: str, run_id: Optional[int], now_ms: int) -> List[Dict[str, Any]]:
        results = []
        for c in candidates:
            verdict = sieve.evaluate(c, ctx)
            trial = self._trial(c, verdict, generator, run_id, now_ms)
            trial_id = await self.repo.record_trial(trial)
            if c.metrics:
                await self.repo.save_backtests(self._backtests(c, trial_id, now_ms, self.settings.rebalance_hours))
            result = self._result(c, verdict, trial_id)
            if self.sink is not None and generator not in UNREGISTERED and c.compiled and verdict.stage != "dedupe":
                await self.sink.record_verdict({**trial, "trial_id": trial_id, "family": c.family,
                                                "parent_hash": c.parent_hash, "metrics": result["metrics"]})
            results.append(result)
        return results

    # ─────────── promocja (F3): HOLDOUT, deflated Sharpe z bieżącym N, korelacja z aktywnymi ───────────

    engine_version = ENGINE_VERSION

    async def promotion_metrics(self, candidates: Sequence[Tuple[str, Optional[int]]], actives: Sequence[str],
                                now_ms: int, holdout_for: Optional[Collection[str]] = None
                                ) -> Dict[str, Dict[str, Any]]:
        """candidates = [(wzór, trial_id ostatniej oceny)] -> metryki DEV, VALIDATION, HOLDOUT i max_corr_active.
        Jedyne miejsce, które ładuje dane HOLDOUT; wynik HOLDOUT zapisuje się jako backtest okresu 'holdout'.
        holdout_for = wzory, którym wolno policzyć i zapisać HOLDOUT (pierwsze użycie); None = wszystkie.
        Reszta dostaje tylko DEV / VALIDATION i korelacje - rejestr decyduje z zapisanego HOLDOUT."""
        first = await self.panels.first_bar_time()
        if first is None:
            raise NoData("no market data yet")
        periods = walk_forward(first, now_ms, self.settings.validation_days, self.settings.holdout_days)
        panel = await self.panels.panel(first, now_ms - HOUR_MS)
        ctx = SieveContext(inputs=panel, periods=periods, settings=self.settings.backtest,
                           thresholds=self.settings.thresholds, **await self._ledgers(),
                           data_start=first_universe_time(panel))
        rows = [t for t in rebalance_rows(panel.times, ctx.settings)
                if periods.dev.start <= panel.times[t] + HOUR_MS < periods.holdout.start]
        active_scores = {}
        for text in actives:
            try:
                active_scores[text] = evaluate(compile_formula(text).node, panel)
            except Exception as e:                    # aktywny wzór nie może zablokować promocji innych
                logger.error(f"Quant promotion: active formula failed to evaluate: {e}")
        out = {}
        H = self.settings.rebalance_hours
        for text, trial_id in candidates:
            try:
                compiled = compile_formula(text)
                score = evaluate(compiled.node, panel)
                result = run_backtest(score, panel, ctx.settings, market_column(panel.symbols), ctx.exposures)
            except Exception as e:
                out[text] = {"error": str(e)}
                continue
            metrics = period_metrics(result, ctx, compiled.fingerprint, compiled.complexity.warmup)
            correlations = {a: score_correlation(score, s, rows) for a, s in active_scores.items() if a != text}
            finite = [abs(v) for v in correlations.values() if v == v]
            metrics["max_corr_active"] = max(finite) if finite else 0.0
            metrics["correlations"] = {a: (v if v == v else None) for a, v in correlations.items()}
            out[text] = metrics
            if holdout_for is not None and text not in holdout_for:
                continue
            hold = result.between(periods.holdout.start, periods.holdout.end, H)
            # wersja silnika przy HOLDOUT: rejestr nie łączy HOLDOUT jednej wersji z DEV innej
            metrics["holdout"] = {**core_metrics(hold, H), "start": periods.holdout.start,
                                  "end": periods.holdout.end, "engine_version": ENGINE_VERSION}
            if trial_id is not None:
                await self.repo.save_backtests([{
                    "formula_hash": compiled.fingerprint, "trial_id": trial_id, "period": "holdout",
                    "start_time": periods.holdout.start, "end_time": periods.holdout.end,
                    "metrics": metrics["holdout"], "equity": equity_curve(hold.times, hold.net),
                    "engine_version": ENGINE_VERSION, "created_at": now_ms}])
        return out

    # ─────────── zapis i raport ───────────

    @staticmethod
    def _trial(c: Candidate, verdict: Verdict, generator: str, run_id: Optional[int], now_ms: int) -> Dict[str, Any]:
        return {"generation_run_id": run_id, "generator": generator, "formula": c.formula,
                "formula_hash": c.compiled.fingerprint if c.compiled else None,
                "canonical": c.compiled.canonical if c.compiled else None, "hypothesis": c.hypothesis or None,
                "at": now_ms, "outcome": verdict.outcome, "stage": verdict.stage, "reject_reason": verdict.reason,
                "sr_period": c.sr_period, "engine_version": ENGINE_VERSION}

    @staticmethod
    def _backtests(c: Candidate, trial_id: int, now_ms: int, hold_hours: int) -> List[Dict[str, Any]]:
        rows = []
        for period, metrics in c.metrics.items():
            sub = c.result.between(metrics["start"], metrics["end"], hold_hours)
            rows.append({"formula_hash": c.compiled.fingerprint, "trial_id": trial_id, "period": period,
                         "start_time": metrics["start"], "end_time": metrics["end"], "metrics": metrics,
                         "equity": equity_curve(sub.times, sub.net), "engine_version": ENGINE_VERSION,
                         "created_at": now_ms})
        return rows

    @staticmethod
    def _result(c: Candidate, verdict: Verdict, trial_id: int) -> Dict[str, Any]:
        return {"trial_id": trial_id, "formula": c.formula, "hypothesis": c.hypothesis,
                "fingerprint": c.compiled.fingerprint if c.compiled else None,
                "outcome": verdict.outcome, "stage": verdict.stage, "reason": verdict.reason,
                "metrics": {p: {k: m.get(k) for k in SUMMARY_KEYS} for p, m in c.metrics.items()}}

    @staticmethod
    def _summary(results: List[Dict[str, Any]], ctx: SieveContext) -> Dict[str, Any]:
        by_stage: Dict[str, int] = {}
        for r in results:
            key = "validated" if r["outcome"] == "validated" else r["stage"]
            by_stage[key] = by_stage.get(key, 0) + 1
        ranked = sorted(results, key=lambda r: -(r["metrics"].get("dev", {}).get("sharpe_net") or -1e9))
        return {"candidates": len(results), "validated": by_stage.get("validated", 0), "rejected_at": by_stage,
                "n_trials": len(set(ctx.ledger) | ctx.history),
                "periods": {p.name: p.as_dict() for p in (ctx.periods.dev, ctx.periods.validation)},
                "results": ranked}

    # ─────────── odczyty ───────────

    async def trial_stats(self) -> Dict[str, Any]:
        stats = await self.repo.trial_stats()
        per_generator: Dict[str, Dict[str, int]] = {}
        for g in stats["groups"]:
            row = per_generator.setdefault(g["generator"], {"trials": 0, "validated": 0})
            row["trials"] += int(g["n"])
            if g["outcome"] == "validated":
                row["validated"] += int(g["n"])
        for row in per_generator.values():
            row["pass_rate"] = row["validated"] / row["trials"] if row["trials"] else None
        return {**stats, "generators": per_generator}
