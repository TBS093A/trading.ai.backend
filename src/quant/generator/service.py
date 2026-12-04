"""
Dzienny przebieg generatora (proces _run_quant_generate):

1. kontekst (spec DSL-a, aktywne wzory, ostatnie próby LLM-a, skrót reżimu sprzed HOLDOUT);
2. jedno wywołanie LLM-a za BudgetGuard (dzienny limit kosztu); tokeny i koszt w quant_generation_runs;
3. propozycje spoza schematu -> próby na etapie 'schema'; reszta przez to samo sito co inne generatory;
4. grupa kontrolna: tyle samo wzorów losowych w tym samym cyklu (pytanie kontrolne: czy LLM jest lepszy).
"""

import logging
from typing import Any, Dict, Optional

from ..registry import ACTIVE
from ..research import ENGINE_VERSION, ResearchService
from ..research.protocol import walk_forward
from ..research.sieve import Candidate
from .context import PromptContextBuilder, market_summary
from .domain import GenerationContext, GeneratorError, parse_proposals, proposal_schema
from .llm import LLMClient
from .settings import GeneratorSettings

logger = logging.getLogger(__name__)

DAY_MS = 24 * 3_600_000
HOUR_MS = 3_600_000
GENERATOR = "llm"


class GeneratorService:
    def __init__(self, llm: Optional[LLMClient], research: ResearchService, registry_repo: Any,
                 settings: GeneratorSettings):
        self.llm = llm
        self.research = research
        self.registry_repo = registry_repo
        self.settings = settings

    async def context(self, now_ms: int) -> GenerationContext:
        actives = await self.registry_repo.list(list(ACTIVE), 100, 0)
        trials = await self.research.repo.trials(GENERATOR, None, None, self.settings.recent_trials, 0)
        builder = PromptContextBuilder(self.settings.proposals).dsl().active(actives).recent_trials(trials)
        first = await self.research.panels.first_bar_time()
        if first is not None:
            rs = self.research.settings
            dev_end = walk_forward(first, now_ms, rs.validation_days, rs.holdout_days).validation.start
            # reżim z ostatnich 30 dni DEV - prompt nie niesie informacji z VALIDATION ani HOLDOUT (wzór
            # dopasowany do reżimu VALIDATION przeszedłby sito na VALIDATION z powodu, który sito ma wykluczać)
            panel = await self.research.panels.panel(max(first, dev_end - 31 * DAY_MS), dev_end - HOUR_MS)
            if len(panel.symbols):
                builder.market(market_summary(panel))
        return builder.task().build()

    async def generate(self, now_ms: int) -> Dict[str, Any]:
        if self.llm is None:
            raise GeneratorError("no LLM client configured")
        s = self.settings
        ctx = await self.context(now_ms)
        params = {"n": s.proposals, "provider": self.llm.provider, "model": self.llm.model,
                  "knowledge_cutoff": s.cutoff, "context": ctx.stats}
        repo = self.research.repo
        run_id = await repo.create_run(GENERATOR, now_ms, params, now_ms)
        try:
            result = await self.llm.complete_structured(ctx.system, ctx.prompt, proposal_schema(s.proposals),
                                                        "formula_proposals")
        except GeneratorError as e:
            usage = e.usage
            await repo.update_run_llm(run_id, self.llm.provider, usage.model if usage else self.llm.model,
                                      ctx.context_hash, usage.input_tokens if usage else None,
                                      usage.output_tokens if usage else None, usage.cost_usd if usage else None)
            await repo.finish_run(run_id, "failed", 0, 0, 0, {}, str(e), now_ms)
            logger.error(f"Quant generator: LLM call failed: {e}")
            return {"run_id": run_id, "error": str(e)}
        await repo.update_run_llm(run_id, result.provider, result.model, ctx.context_hash, result.input_tokens,
                                  result.output_tokens, result.cost_usd)
        proposals, errors = parse_proposals(result.data, ctx.known_hashes, s.proposals)
        for error in errors:
            await repo.record_trial({"generation_run_id": run_id, "generator": GENERATOR, "formula": "",
                                     "formula_hash": None, "canonical": None, "hypothesis": None, "at": now_ms,
                                     "outcome": "rejected", "stage": "schema", "reject_reason": error,
                                     "sr_period": None, "engine_version": ENGINE_VERSION})
        candidates = [Candidate(formula=p.formula, hypothesis=p.hypothesis, family=p.family,
                                parent_hash=p.parent_hash) for p in proposals]
        report = await self.research.evaluate_run(run_id, GENERATOR, candidates, now_ms)
        out = {"run_id": run_id, "cost_usd": result.cost_usd, "input_tokens": result.input_tokens,
               "output_tokens": result.output_tokens, "schema_errors": len(errors),
               "candidates": report["candidates"], "validated": report["validated"],
               "rejected_at": report["rejected_at"]}
        if s.random_control and candidates:
            control = await self.research.run("random", now_ms, n=len(candidates), seed=now_ms // DAY_MS)
            out["control"] = {"run_id": control["run_id"], "candidates": control["candidates"],
                              "validated": control["validated"], "rejected_at": control["rejected_at"]}
        return out
