"""Unit testy generatora LLM: schemat i walidacja propozycji, kontekst promptu (bez liczb VALIDATION, bez nazw
symboli), BudgetGuard, adaptery OpenAI / Anthropic na atrapach SDK, pełny przebieg z grupą kontrolną."""

import asyncio
import json
import unittest
from types import SimpleNamespace

from src.quant.generator import (BudgetExceeded, BudgetGuard, GeneratorError, GeneratorService, GeneratorSettings,
                                 LLMResult, PromptContextBuilder, market_summary, parse_proposals, proposal_schema)
from src.api.llms.anthropic import FALLBACK_BETA, AnthropicAPI
from src.api.llms.openai import OpenaiAPI
from src.quant.generator.adapters.llm import StructuredLLM
from src.quant.registry import Formula, RegistryService, RegistrySettings
from tests.unit.test_quant_registry import MemoryRegistryRepo
from tests.unit.test_quant_research import FakePanels, MemoryResearchRepo, synthetic_panel


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class TestProposals(unittest.TestCase):
    def test_schema_is_strict(self):
        item = proposal_schema(5)["properties"]["proposals"]["items"]
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(set(item["required"]), set(item["properties"]))

    def test_parse_rejects_and_sanitizes(self):
        data = {"proposals": [
            {"formula": "rank(close)", "hypothesis": "x" * 900, "family": "momentum", "parent_hash": "known"},
            {"formula": "rank(open)", "hypothesis": "h", "family": "astrology", "parent_hash": None},
            {"formula": "", "hypothesis": "h", "family": "volume", "parent_hash": None},
            {"formula": "rank(volume)", "hypothesis": "h", "family": "volume", "parent_hash": "made-up"},
            {"formula": "rank(trades)", "hypothesis": "h", "family": "volume", "parent_hash": None},
        ]}
        proposals, errors = parse_proposals(data, ("known",), limit=2)
        self.assertEqual([p.formula for p in proposals], ["rank(close)", "rank(volume)"])
        self.assertEqual(proposals[0].parent_hash, "known")
        self.assertIsNone(proposals[1].parent_hash)                  # nieznany rodzic -> None
        self.assertEqual(len(proposals[0].hypothesis), 500)
        self.assertEqual(len(errors), 3)
        self.assertIn("over the limit", errors[-1])
        self.assertEqual(parse_proposals([], (), 5)[1], ["response has no 'proposals' list"])


class TestContext(unittest.TestCase):
    def test_validation_numbers_and_symbols_never_leak(self):
        active = Formula(id=1, formula_hash="a" * 64, formula="rank(ts_sum(returns, 168))", canonical="",
                         status="paper", generator="llm", created_at=0, status_changed_at=0, family="momentum",
                         metrics={"dev": {"sharpe_net": 1.4, "rank_ic_mean": 0.03},
                                  "validation": {"sharpe_net": 0.7777}, "holdout": {"sharpe_net": 0.8888}})
        trials = [
            {"id": 1, "formula": "rank(close)", "formula_hash": "b" * 64, "outcome": "rejected", "stage": "validation",
             "reject_reason": "validation sharpe_net = 0.4321 < 0.5", "sr_period": 0.05},
            {"id": 2, "formula": "rank(close", "formula_hash": None, "outcome": "rejected", "stage": "parse",
             "reject_reason": "expected ')' (at 10)", "sr_period": None},
        ]
        panel = synthetic_panel(days=40)
        ctx = (PromptContextBuilder(6).dsl().active([active]).recent_trials(trials)
               .market(market_summary(panel)).task().build())
        for leaked in ("0.4321", "0.7777", "0.8888", "BTCUSDT", "C01USDT"):
            self.assertNotIn(leaked, ctx.prompt)
        self.assertIn("failed the out-of-sample validation period", ctx.prompt)
        self.assertIn("expected ')'", ctx.prompt)                     # błąd składni wraca do modelu
        self.assertIn("ts_corr(series, series, window)", ctx.prompt)
        self.assertIn("families missing in the portfolio: reversal", ctx.prompt)
        self.assertEqual(ctx.known_hashes, ("a" * 64, "b" * 64))
        again = (PromptContextBuilder(6).dsl().active([active]).recent_trials(trials)
                 .market(market_summary(panel)).task().build())
        self.assertEqual(ctx.context_hash, again.context_hash)


class FakeLLM:
    provider, model = "fake", "fake-1"

    def __init__(self, data=None, error=None):
        self.data, self.error, self.calls = data, error, []

    async def complete_structured(self, system, prompt, schema, name):
        self.calls.append(prompt)
        if self.error:
            raise self.error
        return LLMResult(self.data, self.provider, self.model, 1000, 200, 0.0123)


class TestBudgetGuard(unittest.TestCase):
    def test_blocks_over_budget(self):
        async def spent():
            return 2.5
        guard = BudgetGuard(FakeLLM({"proposals": []}), 2.0, spent)
        with self.assertRaises(BudgetExceeded):
            run(guard.complete_structured("s", "p", {}, "n"))

    def test_settings_prices_and_provider(self):
        s = GeneratorSettings.from_env({"QUANT_LLM_PROVIDER": "anthropic"})
        self.assertEqual((s.model, s.prices), ("claude-opus-5-5", (4.0, 20.0)))
        self.assertEqual(GeneratorSettings.from_env({}).model, "gpt-4o")
        with self.assertRaises(ValueError):
            GeneratorSettings(model="unknown-model").prices
        with self.assertRaises(ValueError):
            GeneratorSettings.from_env({"QUANT_LLM_PROVIDER": "other"})


def openai_llm(client) -> StructuredLLM:
    """Adapter generatora nad OpenaiAPI z src/api z atrapą SDK."""
    return StructuredLLM(OpenaiAPI(None, client=client), "openai", "gpt-4o", (2.5, 10.0), 4000)


def anthropic_llm(client) -> StructuredLLM:
    return StructuredLLM(AnthropicAPI(client=client), "anthropic", "claude-opus-5-5", (4.0, 20.0), 16000,
                         effort="medium")


def _async(value):
    async def fn(**kwargs):
        fn.kwargs = kwargs
        return value
    return fn


class TestAdapters(unittest.TestCase):
    def test_openai_structured(self):
        response = SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=100_000),
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                refusal=None, content=json.dumps({"proposals": []})))])
        create = _async(response)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        result = run(openai_llm(client).complete_structured("sys", "prompt", {"type": "object"},
                                                            "formula_proposals"))
        self.assertEqual(result.data, {"proposals": []})
        self.assertAlmostEqual(result.cost_usd, 3.5)
        self.assertTrue(create.kwargs["response_format"]["json_schema"]["strict"])

    def test_openai_refusal_keeps_usage(self):
        response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                                   choices=[SimpleNamespace(finish_reason="stop",
                                                            message=SimpleNamespace(refusal="no", content=None))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_async(response))))
        with self.assertRaises(GeneratorError) as e:
            run(openai_llm(client).complete_structured("s", "p", {}, "n"))
        self.assertEqual(e.exception.usage.input_tokens, 10)

    def anthropic_response(self, stop_reason="end_turn", model="claude-opus-5-5"):
        return SimpleNamespace(
            stop_reason=stop_reason, model=model, stop_details=SimpleNamespace(category="cyber"),
            usage=SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000, cache_creation_input_tokens=0,
                                  cache_read_input_tokens=0),
            content=[SimpleNamespace(type="thinking", thinking=""),
                     SimpleNamespace(type="text", text=json.dumps({"proposals": []}))])

    def test_anthropic_structured_output_and_fallbacks(self):
        create = _async(self.anthropic_response())
        client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
        result = run(anthropic_llm(client).complete_structured("sys", "prompt", {"type": "object"},
                                                               "formula_proposals"))
        self.assertEqual(result.data, {"proposals": []})
        self.assertAlmostEqual(result.cost_usd, 6.0)
        self.assertEqual(create.kwargs["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(create.kwargs["output_config"]["effort"], "medium")
        self.assertEqual((create.kwargs["betas"], create.kwargs["fallbacks"]), ([FALLBACK_BETA], "default"))
        self.assertNotIn("tool_choice", create.kwargs)

    def test_anthropic_refusal_and_fallback_pricing(self):
        client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(
            create=_async(self.anthropic_response(stop_reason="refusal")))))
        with self.assertRaises(GeneratorError) as e:
            run(anthropic_llm(client).complete_structured("s", "p", {}, "n"))
        self.assertIn("cyber", str(e.exception))
        # odpowiedział model zastępczy -> koszt wg jego cennika
        client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(
            create=_async(self.anthropic_response(model="claude-sonnet-5-5")))))
        result = run(anthropic_llm(client).complete_structured("s", "p", {}, "n"))
        self.assertAlmostEqual(result.cost_usd, 3.0)
        self.assertEqual(result.model, "claude-sonnet-5-5")

    def test_openai_price_override_is_kept(self):
        response = SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=0),
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(refusal=None, content="{}"))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_async(response))))
        llm = StructuredLLM(OpenaiAPI(None, client=client), "openai", "gpt-4o", (1.0, 1.0), 4000)
        self.assertAlmostEqual(run(llm.complete_structured("s", "p", {}, "n")).cost_usd, 1.0)

    def test_invalid_json_and_truncation(self):
        for finish, content, expected in (("stop", "not json", "not valid JSON"), ("length", "{", "truncated")):
            response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
                                       choices=[SimpleNamespace(finish_reason=finish, message=SimpleNamespace(
                                           refusal=None, content=content))])
            client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_async(response))))
            with self.assertRaises(GeneratorError) as e:
                run(openai_llm(client).complete_structured("s", "p", {}, "n"))
            self.assertIn(expected, str(e.exception))


class GeneratorRepo(MemoryResearchRepo):
    async def trials(self, generator, outcome, run_id, limit, offset):
        rows = [t for t in self.trials_ if generator is None or t["generator"] == generator]
        return list(reversed(rows))[offset:offset + limit]

    async def update_run_llm(self, run_id, provider, model, context_hash, prompt_tokens, output_tokens, cost_usd):
        self.runs_[run_id].update(provider=provider, model=model, context_hash=context_hash,
                                  prompt_tokens=prompt_tokens, output_tokens=output_tokens, cost_usd=cost_usd)

    async def llm_cost_since(self, start_ms):
        return sum(r.get("cost_usd") or 0 for r in self.runs_.values())


class TestGeneratorService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel = synthetic_panel(days=420)
        cls.now = int(cls.panel.times[-1]) + 3_600_000

    def service(self, llm):
        from src.quant.research import ResearchService, ResearchSettings
        registry = RegistryService(MemoryRegistryRepo(), None, RegistrySettings())
        research = ResearchService(FakePanels(self.panel), GeneratorRepo(), ResearchSettings(), sink=registry)
        registry.research = research
        return GeneratorService(llm, research, registry.repo, GeneratorSettings(proposals=3)), registry

    def test_full_run_with_control_group(self):
        llm = FakeLLM({"proposals": [
            {"formula": "rank(trades)", "hypothesis": "drift persists", "family": "momentum", "parent_hash": None},
            {"formula": "rank(close", "hypothesis": "typo", "family": "momentum", "parent_hash": None},
            {"formula": "rank(volume)", "hypothesis": "h", "family": "weather", "parent_hash": None},
        ]})
        service, registry = self.service(llm)
        report = run(service.generate(self.now))
        repo = service.research.repo
        self.assertEqual((report["schema_errors"], report["candidates"], report["validated"]), (1, 2, 1))
        self.assertEqual(repo.runs_[1]["model"], "fake-1")
        self.assertAlmostEqual(repo.runs_[1]["cost_usd"], 0.0123)
        stages = sorted(t["stage"] for t in repo.trials_ if t["generator"] == "llm")
        self.assertEqual(stages, ["parse", "schema", "validation"])
        self.assertEqual(report["control"]["candidates"], 2)                     # tyle samo losowych
        self.assertEqual(run(registry.repo.get(1)).family, "momentum")
        self.assertNotIn("BTCUSDT", llm.calls[0])
        # następny przebieg widzi własne próby (z błędem składni)
        ctx = run(service.context(self.now))
        self.assertIn("rank(close", ctx.prompt)

    def test_market_context_ends_before_validation(self):
        """Prompt nie niesie reżimu z VALIDATION ani HOLDOUT - sito ocenia wzory na VALIDATION."""
        from src.quant.research.protocol import walk_forward
        service, _ = self.service(FakeLLM({"proposals": []}))
        run(service.context(self.now))
        rs = service.research.settings
        periods = walk_forward(int(self.panel.times[0]), self.now, rs.validation_days, rs.holdout_days)
        start, end = service.research.panels.requested
        self.assertLess(end, periods.validation.start)
        self.assertGreaterEqual(periods.validation.start - start, 30 * 24 * 3_600_000)

    def test_llm_failure_is_recorded(self):
        usage = LLMResult({}, "fake", "fake-1", 50, 10, 0.001)
        service, _ = self.service(FakeLLM(error=GeneratorError("model refused (cyber)", usage)))
        report = run(service.generate(self.now))
        run_row = service.research.repo.runs_[report["run_id"]]
        self.assertEqual((run_row["status"], run_row["cost_usd"]), ("failed", 0.001))
        self.assertIn("refused", report["error"])
        self.assertEqual(len(service.research.repo.runs_), 1)                   # bez grupy kontrolnej


if __name__ == "__main__":
    unittest.main()
