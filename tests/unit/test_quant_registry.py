"""Unit testy rejestru wzorów: tablica przejść i guardy, polityka slotów, zapis werdyktów sita, promocja
validated -> paper (HOLDOUT raz na wzór, deflated Sharpe, korelacja, sloty, wygasanie), decyzje admina,
outbox, integracja z research (sito oddaje werdykty do rejestru)."""

import asyncio
import copy
import unittest

from src.quant.registry import (EXPIRED, LIVE, PAPER, REJECTED, RETIRED, VALIDATED, Formula, RegistryError,
                                RegistryService, RegistrySettings, SlotPolicy, TransitionError, check_transition)
from src.quant.registry.domain import DAY_MS

NOW = 1_700_000_000_000


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class MemoryRegistryRepo:
    def __init__(self):
        self.rows = {}
        self.events_ = []
        self.outbox = []

    async def get(self, formula_id):
        return copy.deepcopy(self.rows.get(formula_id))

    async def by_hash(self, formula_hash):
        return next((copy.deepcopy(f) for f in self.rows.values() if f.formula_hash == formula_hash), None)

    async def list(self, statuses, limit, offset):
        rows = [f for f in sorted(self.rows.values(), key=lambda f: -f.id) if not statuses or f.status in statuses]
        return [copy.deepcopy(f) for f in rows[offset:offset + limit]]

    async def insert(self, formula, event):
        formula = copy.deepcopy(formula)
        formula.id = len(self.rows) + 1
        self.rows[formula.id] = formula
        self.events_.append({**event, "formula_id": formula.id})
        return formula.id

    async def update_evaluation(self, formula_id, last_trial_id, score, metrics, holdout_checked_at=None):
        f = self.rows[formula_id]
        f.last_trial_id = last_trial_id or f.last_trial_id
        f.score, f.metrics = score, copy.deepcopy(metrics)
        f.holdout_checked_at = f.holdout_checked_at or holdout_checked_at

    async def transition(self, formula_id, from_status, to_status, event, outbox, updates=None):
        f = self.rows[formula_id]
        if f.status != from_status:
            return False
        f.status = to_status
        for key, value in (updates or {}).items():
            if key == "holdout_checked_at":
                f.holdout_checked_at = f.holdout_checked_at or value
            else:
                setattr(f, key, copy.deepcopy(value))
        self.events_.append({**event, "formula_id": formula_id})
        if outbox:
            self.outbox.append(outbox)
        return True

    async def events(self, formula_id):
        return [e for e in self.events_ if e["formula_id"] == formula_id]

    async def children(self, formula_hash):
        return [copy.deepcopy(f) for f in self.rows.values() if f.parent_hash == formula_hash]

    async def last_event_at(self, kind):
        times = [e["at"] for e in self.events_ if e["kind"] == kind]
        return max(times) if times else None


class FakeResearch:
    """Metryki promocji per wzór; domyślnie wszystko przechodzi."""

    engine_version = 6

    def __init__(self, overrides=None):
        self.overrides = overrides or {}
        self.calls = []
        self.holdout_calls = []

    async def promotion_metrics(self, candidates, actives, now_ms, holdout_for=None):
        self.calls.append((list(candidates), list(actives)))
        self.holdout_calls.append(None if holdout_for is None else set(holdout_for))
        out = {}
        for text, _ in candidates:
            m = {"dev": {"sharpe_net": 1.5, "deflated_sharpe": 0.99, "rank_ic_mean": 0.03},
                 "validation": {"sharpe_net": 1.0},
                 "holdout": {"sharpe_net": 0.8, "n_periods": 55, "engine_version": 6},
                 "max_corr_active": 0.1, "correlations": {}}
            for key, value in self.overrides.get(text, {}).items():
                if isinstance(value, dict):
                    m[key] = {**m[key], **value}
                else:
                    m[key] = value
            out[text] = m
        return out


def verdict(formula, outcome="validated", stage="validation", sharpe=1.5, at=NOW, trial_id=1, **kw):
    return {"formula_hash": f"h:{formula}", "formula": formula, "canonical": formula, "hypothesis": "h",
            "generator": kw.pop("generator", "random"), "generation_run_id": 1, "at": at, "outcome": outcome,
            "stage": stage, "reject_reason": None if outcome == "validated" else "too weak",
            "trial_id": trial_id, "metrics": {"dev": {"sharpe_net": sharpe}}, **kw}


def service(research=None, **settings):
    return RegistryService(MemoryRegistryRepo(), research or FakeResearch(), RegistrySettings(**settings))


def formula(status, changed_at=NOW, **kw):
    return Formula(id=1, formula_hash="h", formula="rank(close)", canonical="rank(close)", status=status,
                   generator="random", created_at=changed_at, status_changed_at=changed_at, **kw)


class TestStateMachine(unittest.TestCase):
    def test_allowed_and_forbidden(self):
        s = RegistrySettings()
        check_transition(formula(VALIDATED), PAPER, NOW, s)
        with self.assertRaises(TransitionError):
            check_transition(formula(REJECTED), PAPER, NOW, s)
        with self.assertRaises(TransitionError):
            check_transition(formula(VALIDATED), LIVE, NOW, s)
        with self.assertRaises(TransitionError):
            check_transition(formula(RETIRED), PAPER, NOW, s)

    def test_live_needs_60_days_of_paper(self):
        s = RegistrySettings()
        with self.assertRaises(TransitionError) as e:
            check_transition(formula(PAPER, NOW - 40 * DAY_MS), LIVE, NOW, s)
        self.assertIn("60", str(e.exception))
        check_transition(formula(PAPER, NOW - 61 * DAY_MS), LIVE, NOW, s)

    def test_min_paper_days_from_env(self):
        self.assertEqual(RegistrySettings.from_env({"QUANT_MIN_PAPER_DAYS": "45"}).min_paper_days, 45)
        self.assertEqual(RegistrySettings.from_env({}).min_paper_days, 60)


class TestSlotPolicy(unittest.TestCase):
    def setUp(self):
        self.policy = SlotPolicy(slots=2, margin=0.3, cooldown_days=7)

    def test_free_slot(self):
        self.assertEqual(self.policy.decide(0.1, [(1, 2.0)], None, NOW).kind, "free")

    def test_replace_weakest_with_margin(self):
        d = self.policy.decide(1.6, [(1, 2.0), (2, 1.2)], None, NOW)
        self.assertEqual((d.kind, d.victim_id), ("replace", 2))
        self.assertEqual(self.policy.decide(1.4, [(1, 2.0), (2, 1.2)], None, NOW).kind, "none")

    def test_one_swap_per_week(self):
        d = self.policy.decide(5.0, [(1, 2.0), (2, 1.2)], NOW - 3 * DAY_MS, NOW)
        self.assertEqual(d.kind, "none")
        self.assertEqual(self.policy.decide(5.0, [(1, 2.0), (2, 1.2)], NOW - 8 * DAY_MS, NOW).kind, "replace")


class TestRecordVerdict(unittest.TestCase):
    def test_new_formula_registered_with_event(self):
        s = service()
        run(s.record_verdict(verdict("rank(close)")))
        run(s.record_verdict(verdict("rank(open)", outcome="rejected", stage="dev")))
        self.assertEqual([f.status for f in run(s.repo.list(None, 10, 0))], [REJECTED, VALIDATED])
        self.assertEqual(s.repo.events_[0]["kind"], "registered")
        self.assertIn("dev: too weak", s.repo.events_[1]["reason"])
        self.assertEqual(s.repo.outbox, [])                     # outbox tylko dla promocji i emerytury

    def test_reevaluation_moves_status(self):
        s = service()
        run(s.record_verdict(verdict("rank(close)", outcome="rejected", stage="dev")))
        run(s.record_verdict(verdict("rank(close)", trial_id=2, sharpe=1.8)))
        f = run(s.repo.get(1))
        self.assertEqual((f.status, f.last_trial_id, f.score), (VALIDATED, 2, 1.8))
        run(s.record_verdict(verdict("rank(close)", outcome="rejected", stage="validation", trial_id=3)))
        self.assertEqual(run(s.repo.get(1)).status, REJECTED)

    def test_holdout_rejected_never_comes_back(self):
        s = service()
        run(s.record_verdict(verdict("rank(close)")))
        s.repo.rows[1].status, s.repo.rows[1].holdout_checked_at = REJECTED, NOW
        run(s.record_verdict(verdict("rank(close)", trial_id=2)))
        self.assertEqual(run(s.repo.get(1)).status, REJECTED)

    def test_genealogy(self):
        s = service()
        run(s.record_verdict(verdict("rank(close)")))
        run(s.record_verdict(verdict("rank(close) * 2", parent_hash="h:rank(close)")))
        trace = run(s.trace(1))
        self.assertEqual([c["formula"] for c in trace["children"]], ["rank(close) * 2"])
        self.assertEqual(run(s.trace(2))["parent"]["formula"], "rank(close)")


class TestPromotion(unittest.TestCase):
    def test_promotes_one_per_pass_best_first(self):
        s = service()
        run(s.record_verdict(verdict("a", sharpe=1.2)))
        run(s.record_verdict(verdict("b", sharpe=2.0)))
        report = run(s.promote(NOW + DAY_MS))
        self.assertEqual(report["promoted"], [2])
        self.assertEqual(report["waiting"], [{"id": 1, "reason": "one promotion per pass"}])
        self.assertEqual(s.repo.outbox[0]["topic"], "formula.promoted")
        self.assertIsNotNone(run(s.repo.get(1)).holdout_checked_at)   # HOLDOUT policzony także czekającym
        self.assertEqual(run(s.promote(NOW + 2 * DAY_MS))["promoted"], [1])

    def test_holdout_and_dsr_gate(self):
        research = FakeResearch({"a": {"holdout": {"sharpe_net": -0.4}}, "b": {"dev": {"deflated_sharpe": 0.6}}})
        s = service(research)
        run(s.record_verdict(verdict("a")))
        run(s.record_verdict(verdict("b")))
        report = run(s.promote(NOW + DAY_MS))
        self.assertEqual(sorted(r["id"] for r in report["rejected"]), [1, 2])
        self.assertTrue(all(f.status == REJECTED for f in run(s.repo.list(None, 10, 0))))

    def test_holdout_checked_once(self):
        research = FakeResearch({"a": {"max_corr_active": 0.95}})
        s = service(research)
        run(s.record_verdict(verdict("a")))
        run(s.promote(NOW + DAY_MS))                          # czeka (korelacja), HOLDOUT zapamiętany = 0.8
        research.overrides["a"] = {"holdout": {"sharpe_net": -1.0}}   # nowy HOLDOUT byłby ujemny
        report = run(s.promote(NOW + 2 * DAY_MS))
        self.assertEqual(report["promoted"], [1])
        self.assertEqual(run(s.repo.get(1)).metrics["holdout"]["sharpe_net"], 0.8)

    def test_holdout_from_another_engine_is_not_reused(self):
        """#27: HOLDOUT zapisany w v5 nie wchodzi do decyzji v6 - wzór czeka na człowieka, a ślad użycia
        HOLDOUT (wynik v5 i holdout_checked_at) zostaje."""
        research = FakeResearch({"a": {"max_corr_active": 0.95, "holdout": {"engine_version": 5}}})
        s = service(research)
        run(s.record_verdict(verdict("a")))
        run(s.promote(NOW + DAY_MS))                          # czeka (korelacja), HOLDOUT v5 zapamiętany
        checked = run(s.repo.get(1)).holdout_checked_at
        self.assertIsNotNone(checked)
        research.overrides["a"] = {"holdout": {"engine_version": 6, "sharpe_net": 2.0}}   # silnik podbity
        for day in (2, 3):
            report = run(s.promote(NOW + day * DAY_MS))
            self.assertEqual(report["promoted"], [])
            self.assertIn("HOLDOUT already used on engine v5, current engine v6", report["waiting"][0]["reason"])
        self.assertEqual(len(research.calls), 1)          # #36: zablokowany wzór nie trafia do researchu
        f = run(s.repo.get(1))
        self.assertEqual((f.status, f.holdout_checked_at), (VALIDATED, checked))
        self.assertEqual(f.metrics["holdout"]["engine_version"], 5)

    def test_holdout_requested_only_on_first_use(self):
        research = FakeResearch({"a": {"max_corr_active": 0.95}})
        s = service(research)
        run(s.record_verdict(verdict("a")))
        run(s.promote(NOW + DAY_MS))
        run(s.promote(NOW + 2 * DAY_MS))
        self.assertEqual(research.holdout_calls, [{"a"}, set()])   # druga próba: tylko DEV i korelacje

    def test_correlated_formula_waits(self):
        s = service(FakeResearch({"a": {"max_corr_active": 0.9}}))
        run(s.record_verdict(verdict("a")))
        report = run(s.promote(NOW + DAY_MS))
        self.assertIn("max_corr_active", report["waiting"][0]["reason"])
        self.assertEqual(run(s.repo.get(1)).status, VALIDATED)

    def test_expires_after_ttl(self):
        s = service()
        run(s.record_verdict(verdict("a")))
        report = run(s.promote(NOW + 15 * DAY_MS))
        self.assertEqual(report["expired"], [1])
        self.assertEqual(run(s.repo.get(1)).status, EXPIRED)

    def test_full_slots_replace_weakest(self):
        s = service(paper_slots=1)
        run(s.record_verdict(verdict("old", sharpe=1.0)))
        run(s.promote(NOW + DAY_MS))
        run(s.record_verdict(verdict("new", sharpe=1.5, at=NOW + DAY_MS)))
        report = run(s.promote(NOW + 2 * DAY_MS))
        self.assertEqual((report["promoted"], report["replaced"]), ([2], [1]))
        self.assertEqual(run(s.repo.get(1)).status, RETIRED)
        self.assertEqual([o["topic"] for o in s.repo.outbox],
                         ["formula.promoted", "formula.retired", "formula.promoted"])
        self.assertEqual(s.research.calls[-1][1], ["old"])     # aktywne wzory idą do korelacji

    def test_admin_live_and_retire(self):
        s = service(live_slots=1)
        run(s.record_verdict(verdict("a")))
        run(s.record_verdict(verdict("b")))
        run(s.promote(NOW + DAY_MS))
        run(s.promote(NOW + 2 * DAY_MS))
        with self.assertRaises(TransitionError):
            run(s.promote_live(1, "admin:x", NOW + 5 * DAY_MS))     # za krótko na paper
        f = run(s.promote_live(1, "admin:x", NOW + 70 * DAY_MS))
        self.assertEqual(f.status, LIVE)
        with self.assertRaises(RegistryError) as e:
            run(s.promote_live(2, "admin:x", NOW + 70 * DAY_MS))     # jedyny slot live zajęty
        self.assertIn("live slots", str(e.exception))
        run(s.retire(1, "admin:x", "drawdown", NOW + 71 * DAY_MS))
        self.assertEqual(run(s.repo.get(1)).status, RETIRED)
        self.assertEqual(s.repo.events_[-1]["actor"], "admin:x")
        with self.assertRaises(LookupError):
            run(s.retire(99, "admin:x", "", NOW))


class TestResearchToRegistry(unittest.TestCase):
    """Sito na syntetycznym panelu oddaje werdykty do rejestru; adhoc nie trafia do rejestru; promocja liczy
    HOLDOUT na pełnym panelu."""

    @classmethod
    def setUpClass(cls):
        from tests.unit.test_quant_research import (FakePanels, MemoryResearchRepo, synthetic_panel)
        from src.quant.research import ResearchService, ResearchSettings

        cls.panel = synthetic_panel(days=420)
        cls.now = int(cls.panel.times[-1]) + 3_600_000
        cls.make = lambda self: _pair(FakePanels(cls.panel), MemoryResearchRepo(), ResearchService,
                                      ResearchSettings)

    def test_sieve_feeds_registry_and_promotion(self):
        research, registry = self.make()
        run(research.backtest_formula("rank(trades)", self.now))                   # adhoc - poza rejestrem
        self.assertEqual(registry.repo.rows, {})
        run(research.backtest_formula("rank(trades)", self.now, generator="manual"))
        run(research.backtest_formula("rank(close", self.now, generator="manual"))  # parse - tylko księga
        f = run(registry.repo.get(1))
        self.assertEqual((f.status, f.generator), (VALIDATED, "manual"))
        self.assertEqual(len(registry.repo.rows), 1)
        report = run(registry.promote(self.now))
        self.assertEqual(report["promoted"], [1])
        promoted = run(registry.repo.get(1))
        self.assertGreater(promoted.metrics["holdout"]["sharpe_net"], 0)
        self.assertIn("holdout", {b["period"] for b in research.repo.backtests_})
        _, end = research.panels.requested
        self.assertEqual(end, self.now - 3_600_000)                              # promocja widzi HOLDOUT

    def test_used_holdout_is_never_recomputed(self):
        """#36: HOLDOUT innej wersji silnika - czeka bez nowego zapisu HOLDOUT; ta sama wersja - decyzja
        z zapisanego wyniku, też bez nowego zapisu; pierwsze użycie - jeden zapis."""
        research, registry = self.make()
        run(research.backtest_formula("rank(trades)", self.now, generator="manual"))
        holdouts = lambda: [b for b in research.repo.backtests_ if b["period"] == "holdout"]   # noqa: E731
        f = registry.repo.rows[1]                                                # wiersz w repo (nie kopia)
        f.holdout_checked_at = self.now - 86_400_000
        f.metrics = {**f.metrics, "holdout": {"sharpe_net": 1.0, "engine_version": research.engine_version - 1}}
        for _ in range(2):
            report = run(registry.promote(self.now))
            self.assertIn("manual decision", report["waiting"][0]["reason"])
        self.assertEqual(holdouts(), [])
        f.metrics["holdout"]["engine_version"] = research.engine_version         # ta sama wersja
        report = run(registry.promote(self.now))
        self.assertEqual(report["promoted"], [1])                                # decyzja z zapisanego HOLDOUT
        self.assertEqual(holdouts(), [])
        self.assertEqual(run(registry.repo.get(1)).metrics["holdout"]["sharpe_net"], 1.0)


def _pair(panels, repo, research_cls, settings_cls):
    registry = RegistryService(MemoryRegistryRepo(), None, RegistrySettings())
    research = research_cls(panels, repo, settings_cls(), sink=registry)
    registry.research = research
    return research, registry


if __name__ == "__main__":
    unittest.main()
