"""
Przypadki użycia rejestru: zapis werdyktów sita, dzienna promocja validated -> paper, ręczne paper -> live
i emerytura, odczyty z historią.

Promocja (raz dziennie, po ocenie kandydatów):
1. validated starsze niż 14 dni bez slotu -> expired;
2. bramka HOLDOUT (raz na wzór; wynik zapamiętany) i deflated Sharpe z bieżącym N -> albo rejected;
3. korelacja z aktywnymi wzorami (paper + live) <= 0.7, inaczej czeka;
4. polityka slotów: wolny slot albo wypchnięcie najsłabszego (histereza, maks. 1 podmiana na tydzień).
"""

import logging
from typing import Any, Dict, List, Optional

from ..research.protocol import MinMetric
from .domain import (ACTIVE, EXPIRED, LIVE, OUTBOX_TOPICS, PAPER, REJECTED, RETIRED, VALIDATED, DAY_MS, Formula,
                     RegistryError, RegistrySettings, check_transition)
from .ports import PromotionResearch, RegistryRepository
from .slots import SlotPolicy

logger = logging.getLogger(__name__)

SYSTEM = "system"
PROMOTION_KEYS = ("sharpe_net", "rank_ic_mean", "deflated_sharpe", "n_trials", "n_periods", "turnover")


class RegistryService:
    def __init__(self, repo: RegistryRepository, research: Optional[PromotionResearch],
                 settings: RegistrySettings = RegistrySettings()):
        self.repo = repo
        self.research = research
        self.settings = settings
        self.paper_slots = SlotPolicy(settings.paper_slots, settings.swap_margin, settings.swap_cooldown_days)

    # ─────────── przejścia ───────────

    async def _transition(self, f: Formula, to_status: str, actor: str, reason: str, now_ms: int,
                          kind: str = "status", metrics: Optional[Dict[str, Any]] = None,
                          updates: Optional[Dict[str, Any]] = None) -> None:
        check_transition(f, to_status, now_ms, self.settings)
        event = {"at": now_ms, "kind": kind, "from_status": f.status, "to_status": to_status, "actor": actor,
                 "reason": reason, "metrics": metrics}
        topic = OUTBOX_TOPICS.get(to_status)
        outbox = None if topic is None else {"at": now_ms, "topic": topic, "payload": {
            "formula_id": f.id, "formula_hash": f.formula_hash, "formula": f.formula, "from_status": f.status,
            "to_status": to_status, "reason": reason}}
        ok = await self.repo.transition(f.id, f.status, to_status, event, outbox,
                                        {"status_changed_at": now_ms, **(updates or {})})
        if not ok:
            raise RegistryError(f"formula #{f.id} changed status concurrently")
        logger.info(f"Quant registry: #{f.id} {f.status} -> {to_status} ({actor}: {reason})")
        f.status, f.status_changed_at = to_status, now_ms

    # ─────────── werdykty sita (port VerdictSink modułu research) ───────────

    async def record_verdict(self, v: Dict[str, Any]) -> None:
        dev = (v.get("metrics") or {}).get("dev") or {}
        score = dev.get("sharpe_net")
        validated = v["outcome"] == "validated"
        reason = "passed the sieve" if validated else f"{v['stage']}: {v.get('reject_reason')}"
        existing = await self.repo.by_hash(v["formula_hash"])
        if existing is None:
            f = Formula(id=0, formula_hash=v["formula_hash"], formula=v["formula"], canonical=v["canonical"],
                        status=VALIDATED if validated else REJECTED, generator=v["generator"],
                        created_at=v["at"], status_changed_at=v["at"], hypothesis=v.get("hypothesis"),
                        family=v.get("family"), parent_hash=v.get("parent_hash"),
                        generation_run_id=v.get("generation_run_id"), last_trial_id=v["trial_id"], score=score,
                        metrics=v.get("metrics") or {})
            await self.repo.insert(f, {"at": v["at"], "kind": "registered", "from_status": None,
                                       "to_status": f.status, "actor": v["generator"], "reason": reason,
                                       "metrics": v.get("metrics")})
            return
        await self.repo.update_evaluation(existing.id, v["trial_id"], score,
                                          {**existing.metrics, **(v.get("metrics") or {})})
        actor = v["generator"]
        if validated and existing.status in (REJECTED, EXPIRED) and existing.holdout_checked_at is None:
            # HOLDOUT sprawdza się raz na wzór - odrzucony na nim nie wraca przez ponowną ocenę
            await self._transition(existing, VALIDATED, actor, "re-evaluated on newer data", v["at"],
                                   metrics=v.get("metrics"))
        elif not validated and existing.status == VALIDATED:
            await self._transition(existing, REJECTED, actor, f"re-evaluated: {reason}", v["at"],
                                   metrics=v.get("metrics"))

    # ─────────── promocja validated -> paper ───────────

    def promotion_failures(self, holdout: Dict[str, Any], dev: Dict[str, Any]) -> List[str]:
        spec = (MinMetric("holdout", "sharpe_net", self.settings.holdout_min_sharpe)
                & MinMetric("dev", "deflated_sharpe", self.settings.min_deflated_sharpe))
        return spec.failures({"holdout": holdout, "dev": dev})

    async def promote(self, now_ms: int) -> Dict[str, Any]:
        report: Dict[str, List[Any]] = {"expired": [], "rejected": [], "promoted": [], "replaced": [], "waiting": []}
        candidates = []
        for f in await self.repo.list([VALIDATED], 1000, 0):
            if now_ms - f.status_changed_at > self.settings.validated_ttl_days * DAY_MS:
                await self._transition(f, EXPIRED, SYSTEM, f"no slot within {self.settings.validated_ttl_days} days",
                                       now_ms)
                report["expired"].append(f.id)
            else:
                candidates.append(f)
        if not candidates:
            return report
        candidates.sort(key=lambda f: (-(f.score if f.score is not None else float("-inf")), f.id))
        # HOLDOUT już raz użyty: wolno wrócić tylko do wyniku z tej samej wersji silnika, inaczej decyzja
        # łączyłaby HOLDOUT jednej mechaniki z DEV innej. Nowy HOLDOUT nie jest uczciwy (dane już widziane),
        # więc automat czeka na człowieka - zanim cokolwiek policzy i zapisze; zapisany wynik zostaje jako ślad.
        current = self.research.engine_version
        ready = []
        for f in candidates:
            stored = (f.metrics.get("holdout") or {}).get("engine_version")
            if f.holdout_checked_at is not None and stored != current:
                report["waiting"].append({"id": f.id, "reason": f"HOLDOUT already used on engine v{stored}, "
                                                               f"current engine v{current}: manual decision"})
            else:
                ready.append(f)
        candidates = ready
        if not candidates:
            return report
        actives = await self.repo.list(list(ACTIVE), 1000, 0)
        # HOLDOUT liczony (i zapisywany) tylko przy pierwszym użyciu; ponowna próba bierze zapisany wynik
        metrics = await self.research.promotion_metrics(
            [(f.formula, f.last_trial_id) for f in candidates], [a.formula for a in actives], now_ms,
            holdout_for={f.formula for f in candidates if f.holdout_checked_at is None})
        last_swap = await self.repo.last_event_at("replaced")
        promoted = 0
        for f in candidates:
            m = metrics.get(f.formula) or {"error": "not evaluated"}
            if "error" in m:
                report["waiting"].append({"id": f.id, "reason": f"evaluation error: {m['error']}"})
                continue
            first_check = f.holdout_checked_at is None
            holdout = m["holdout"] if first_check else f.metrics["holdout"]
            summary = {k: m["dev"].get(k) for k in PROMOTION_KEYS}
            decision_metrics = {"holdout": {k: holdout.get(k) for k in PROMOTION_KEYS if k in holdout},
                                "dev": summary, "max_corr_active": m["max_corr_active"],
                                "correlations": m["correlations"]}
            updates = {"metrics": {**f.metrics, "holdout": holdout, "promotion": decision_metrics}}
            if first_check:
                updates["holdout_checked_at"] = now_ms
            failures = self.promotion_failures(holdout, m["dev"])
            if failures:
                await self._transition(f, REJECTED, SYSTEM, "promotion gate: " + "; ".join(failures), now_ms,
                                       metrics=decision_metrics, updates=updates)
                report["rejected"].append({"id": f.id, "reason": failures})
                continue
            if first_check:
                await self.repo.update_evaluation(f.id, f.last_trial_id, f.score, updates["metrics"],
                                                  holdout_checked_at=now_ms)
                f.holdout_checked_at = now_ms
            if promoted >= self.settings.promotions_per_pass:
                report["waiting"].append({"id": f.id, "reason": "one promotion per pass"})
                continue
            if m["max_corr_active"] > self.settings.max_corr_active:
                report["waiting"].append({"id": f.id, "reason": f"max_corr_active = {m['max_corr_active']:.2f} > "
                                                               f"{self.settings.max_corr_active:g}"})
                continue
            paper = [(a.id, a.score) for a in actives if a.status == PAPER]
            decision = self.paper_slots.decide(f.score, paper, last_swap, now_ms)
            if decision.kind == "none":
                report["waiting"].append({"id": f.id, "reason": decision.reason})
                continue
            if decision.kind == "replace":
                victim = next(a for a in actives if a.id == decision.victim_id)
                await self._transition(victim, RETIRED, SYSTEM, f"replaced by #{f.id}", now_ms, kind="replaced")
                actives = [a for a in actives if a.id != victim.id]
                report["replaced"].append(victim.id)
                last_swap = now_ms
            await self._transition(f, PAPER, SYSTEM, decision.reason, now_ms, metrics=decision_metrics,
                                   updates={"metrics": updates["metrics"]})
            actives.append(f)
            report["promoted"].append(f.id)
            promoted += 1
        return report

    # ─────────── decyzje admina ───────────

    async def promote_live(self, formula_id: int, actor: str, now_ms: int) -> Formula:
        f = await self._get(formula_id)
        live = await self.repo.list([LIVE], 1000, 0)
        if f.status == PAPER and len(live) >= self.settings.live_slots:
            raise RegistryError(f"all {self.settings.live_slots} live slots are taken - retire one first")
        await self._transition(f, LIVE, actor, "manual promotion by admin", now_ms)
        return f

    async def retire(self, formula_id: int, actor: str, reason: str, now_ms: int) -> Formula:
        f = await self._get(formula_id)
        await self._transition(f, RETIRED, actor, reason or "retired by admin", now_ms)
        return f

    # ─────────── odczyty ───────────

    async def _get(self, formula_id: int) -> Formula:
        f = await self.repo.get(formula_id)
        if f is None:
            raise LookupError(f"formula #{formula_id} not found")
        return f

    async def trace(self, formula_id: int) -> Dict[str, Any]:
        f = await self._get(formula_id)
        parent = await self.repo.by_hash(f.parent_hash) if f.parent_hash else None
        children = await self.repo.children(f.formula_hash)
        return {"formula": f.as_dict(), "events": await self.repo.events(f.id),
                "parent": parent.as_dict() if parent else None, "children": [c.as_dict() for c in children]}
