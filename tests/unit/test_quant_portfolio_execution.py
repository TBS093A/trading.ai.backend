"""Unit testy fazy F4: łączenie wzorów i vol targeting (portfolio), plan rebalansu, PaperVenue, guardy,
rebalans konta 'formula' end-to-end na syntetycznym panelu, monitor (dzienne IC, reguły emerytury, raport)
i alerty z outboxu. Repozytoria w pamięci - bez bazy."""

import copy
import unittest

import numpy as np

from src.quant.execution import (ExecutionService, ExecutionSettings, FormulaAccountSettings, GuardContext,
                                 Order, PaperVenue, Position, SymbolRules, TrackingSettings, account_cash,
                                 apply_fill, divergence, period_tracking, plan_rebalance, round_step, run_guards,
                                 tracking_summary)
from src.quant.market_data import Panel
from src.quant.monitor import (AlertDispatcher, MonitorService, MonitorSettings, correlation_victims,
                               drawdown_rule, ic_rule, max_drawdown, realized_icir, render)
from src.quant.portfolio import (PortfolioSettings, build_targets, combine_scores, daily_returns, formula_alphas,
                                 ledoit_wolf, limit_turnover, normalize, portfolio_vol, vol_target)
from src.quant.registry import LIVE, PAPER, RETIRED, Formula, RegistryService, RegistrySettings
from src.quant.research import BacktestSettings
from src.quant.research.backtest import HOUR_MS

from .test_quant_registry import MemoryRegistryRepo
from .test_quant_research import START, SYMBOLS, run, synthetic_panel

DAY_MS = 24 * HOUR_MS


# ─────────── portfolio ───────────

class TestCombine(unittest.TestCase):
    def test_normalize_winsorizes_and_keeps_nan(self):
        x = np.array([0, 1, 2, 3, 4, 5, 6, 7, 8, 1000.0, np.nan])
        z = normalize(x)
        self.assertTrue(np.isnan(z[-1]))
        self.assertLessEqual(np.nanmax(z), 3.0)
        self.assertTrue(np.isnan(normalize(np.array([1.0, 2, np.nan]))).all())   # < MIN_ASSETS

    def test_alphas_proportional_to_positive_icir_else_equal(self):
        np.testing.assert_allclose(formula_alphas([0.2, 0.6, -0.5]), [0.25, 0.75, 0.0])
        np.testing.assert_allclose(formula_alphas([None, None]), [0.5, 0.5])
        np.testing.assert_allclose(formula_alphas([-0.1, float("nan")]), [0.5, 0.5])
        self.assertEqual(len(formula_alphas([])), 0)

    def test_combine_uses_only_present_components(self):
        a = np.array([1, 2, 3, 4, 5, 6.0])
        b = np.array([6, 5, 4, 3, 2, np.nan])
        c = combine_scores([a, b], [0.5, 0.5])
        self.assertFalse(np.isnan(c).any())
        # pojedynczy wzór z wagą 1 = jego z-score
        np.testing.assert_allclose(combine_scores([a], [1.0]), normalize(a))
        both_nan = combine_scores([np.full(6, np.nan), np.full(6, np.nan)], [0.5, 0.5])
        self.assertTrue(np.isnan(both_nan).all())

    def test_ledoit_wolf_is_symmetric_psd_and_shrinks(self):
        rng = np.random.default_rng(1)
        r = rng.normal(0, 0.02, (30, 12))
        cov = ledoit_wolf(r)
        np.testing.assert_allclose(cov, cov.T)
        self.assertGreater(np.linalg.eigvalsh(cov).min(), 0)
        sample = np.cov(r.T, bias=True)
        # shrinkage zbliża do diagonali: korelacje poza przekątną mniejsze co do modułu
        off = ~np.eye(12, dtype=bool)
        self.assertLess(np.abs(cov[off]).sum(), np.abs(sample[off]).sum())

    def test_vol_target_hits_target_and_respects_max_gross(self):
        rng = np.random.default_rng(2)
        r = rng.normal(0, 0.03, (40, 10))
        w = np.array([0.1] * 5 + [-0.1] * 5)
        s = PortfolioSettings(target_vol_annual=0.2, max_gross=10.0)
        out = vol_target(w, r, s)
        self.assertAlmostEqual(portfolio_vol(out["weights"], r), 0.2, places=6)
        capped = vol_target(w, r, PortfolioSettings(target_vol_annual=50.0, max_gross=1.5))
        self.assertAlmostEqual(np.abs(capped["weights"]).sum(), 1.5)
        same = vol_target(w, np.zeros((1, 10)), s)          # brak historii -> bez zmian
        np.testing.assert_allclose(same["weights"], w)

    def test_limit_turnover(self):
        cur = np.array([0.5, -0.5, 0.0])
        tgt = np.array([-0.5, 0.5, 0.0])
        out = limit_turnover(tgt, cur, 0.5)
        self.assertAlmostEqual(np.abs(out - cur).sum(), 0.5)
        np.testing.assert_allclose(limit_turnover(cur, cur, 0.5), cur)

    def test_build_targets_initial_build_ignores_turnover_cap(self):
        rng = np.random.default_rng(3)
        r = rng.normal(0, 0.02, (31, 12))
        s = PortfolioSettings(max_turnover=0.1, target_vol_annual=0.2)
        score = np.arange(12, dtype=float)
        first = build_targets([score], [1.0], r, np.zeros(12), s)
        self.assertGreater(first["turnover"], 0.1)
        second = build_targets([-score], [1.0], r, first["weights"], s)
        self.assertAlmostEqual(second["turnover"], 0.1)
        self.assertGreater(second["turnover_wanted"], 0.1)

    def test_daily_returns_shape(self):
        close = np.cumprod(np.full((24 * 10, 3), 1.001), axis=0)
        r = daily_returns(close, np.arange(240), 239, 5)
        self.assertEqual(r.shape, (5, 3))
        np.testing.assert_allclose(r, 1.001 ** 24 - 1)


# ─────────── execution: domena, plan ───────────

class TestApplyFill(unittest.TestCase):
    def test_open_add_reduce_flip(self):
        p, realized = apply_fill(Position("X"), 2, 100, 0.1)
        self.assertEqual((p.qty, p.avg_price, realized), (2, 100, 0))
        p, _ = apply_fill(p, 2, 110, 0.1)
        self.assertAlmostEqual(p.avg_price, 105)
        p, realized = apply_fill(p, -1, 120, 0.1)
        self.assertAlmostEqual(realized, 15)
        self.assertAlmostEqual(p.avg_price, 105)
        p, realized = apply_fill(p, -5, 100, 0.1)           # 3 zamknięte, 2 short po 100
        self.assertAlmostEqual(realized, -15)
        self.assertEqual((p.qty, p.avg_price), (-2, 100))
        p, realized = apply_fill(p, 2, 90, 0.1)
        self.assertEqual((p.qty, p.avg_price), (0.0, 0.0))
        self.assertAlmostEqual(realized, 20)
        self.assertAlmostEqual(p.realized_pnl, 20)
        self.assertAlmostEqual(p.fees, 0.5)


class TestPlan(unittest.TestCase):
    def test_reductions_before_increases_and_flip_splits(self):
        plan = plan_rebalance(1, 7, 10_000, {"A": 0.1, "B": -0.1, "C": 0.05},
                              {"A": -5.0, "B": -10.0, "D": 3.0}, {"A": 100, "B": 100, "C": 50, "D": 10},
                              {}, 10)
        kinds = [(o.symbol, o.side, o.reduce_only) for o in plan.orders]
        first_increase = next(i for i, o in enumerate(plan.orders) if not o.reduce_only)
        self.assertTrue(all(o.reduce_only for o in plan.orders[:first_increase]))
        self.assertTrue(all(not o.reduce_only for o in plan.orders[first_increase:]))
        self.assertIn(("A", "buy", True), kinds)       # short 5 -> zero
        self.assertIn(("A", "buy", False), kinds)      # zero -> long 10
        self.assertIn(("D", "sell", True), kinds)      # brak wagi -> zamknięcie
        a = {o.client_order_id: o.qty for o in plan.orders if o.symbol == "A"}
        self.assertEqual(a, {"q1-7-A-r": 5.0, "q1-7-A-i": 10.0})
        self.assertNotIn("B", [o.symbol for o in plan.orders])   # już na celu

    def test_small_changes_skipped_but_full_close_always(self):
        plan = plan_rebalance(1, 1, 10_000, {"A": 0.1005}, {"A": 10.0, "B": 0.01}, {"A": 100, "B": 100}, {}, 10)
        self.assertEqual([o.symbol for o in plan.orders], ["B"])          # 1 USDT zamknięcia mimo minimum
        self.assertEqual(plan.skipped[0]["reason"], "min_trade_notional")

    def test_missing_price_and_step_rounding(self):
        plan = plan_rebalance(1, 1, 10_000, {"A": 0.1, "Z": 0.1}, {}, {"A": 30.0}, {"A": SymbolRules(0.5)}, 10)
        self.assertEqual(plan.orders[0].qty, 33.0)          # 33.33 -> krok 0.5 w dół
        self.assertEqual(plan.skipped, [{"symbol": "Z", "reason": "no_price"}])
        self.assertEqual(round_step(1.26, 0.25), 1.25)


class MemoryExecRepo:
    def __init__(self):
        self.positions_ = {}
        self.fills_ = {}
        self.rebalances_ = {}
        self.targets = {}

    async def positions(self, account_id):
        return copy.deepcopy(self.positions_.get(account_id, {}))

    async def fill_by_client_id(self, cid):
        return self.fills_.get(cid)

    async def record_fill(self, account_id, rebalance_id, fill, position):
        self.fills_[fill.client_order_id] = fill
        self.positions_.setdefault(account_id, {})[position.symbol] = copy.deepcopy(position)

    async def save_positions(self, account_id, positions):
        for p in positions:
            self.positions_.setdefault(account_id, {})[p.symbol] = copy.deepcopy(p)

    async def rebalance_at(self, account_id, at):
        return next((dict(r) for r in self.rebalances_.values() if r["account_id"] == account_id and r["at"] == at),
                    None)

    async def create_rebalance(self, account_id, at, created_at):
        rid = len(self.rebalances_) + 1
        self.rebalances_[rid] = {"id": rid, "account_id": account_id, "at": at, "status": "planned"}
        return rid

    async def update_rebalance(self, rebalance_id, status, reason=None, plan=None, summary=None, finished_at=None):
        r = self.rebalances_[rebalance_id]
        r["status"] = status
        r["reason"] = reason or r.get("reason")
        r["summary_json"] = summary or r.get("summary_json")

    async def last_rebalance(self, account_id, before):
        rows = [r for r in self.rebalances_.values() if r["account_id"] == account_id and r["at"] < before]
        return dict(max(rows, key=lambda r: r["at"])) if rows else None

    async def save_target(self, account_id, at, weights, formulas, meta):
        self.targets[(account_id, at)] = {"weights": weights, "formulas": formulas, "meta": meta}

    async def rebalances(self, account_id, limit, offset):
        rows = sorted((r for r in self.rebalances_.values() if r["account_id"] == account_id),
                      key=lambda r: r["at"], reverse=True)
        return [dict(r) for r in rows[offset:offset + limit]]

    async def latest_target(self, account_id):
        return None

    async def target_at(self, account_id, at):
        t = self.targets.get((account_id, at))
        return copy.deepcopy({"weights_json": t["weights"], "formulas_json": t["formulas"],
                              "meta_json": t["meta"]}) if t else None

    async def fills(self, account_id, limit, offset):
        return list(self.fills_.values())


class MemoryAccounts:
    def __init__(self, **account):
        self.account = {"id": 1, "name": "q", "exchange": "paper", "strategy": "formula", "enabled": True,
                        "starting_equity": 10_000.0, "cash": 10_000.0, "peak_equity": 10_000.0,
                        "kill_switch": False, "kill_reason": None, "risk_json": {}, **account}
        self.equity = []
        self.events = []

    async def formula_accounts(self, enabled_only=True):
        return [dict(self.account)]

    async def get(self, account_id):
        return dict(self.account)

    async def update(self, account_id, **fields):
        self.account.update(fields)

    async def snapshot_equity(self, account_id, market_time, equity, cash, open_positions):
        self.equity.append((market_time, equity))

    async def equity_before(self, account_id, market_time):
        rows = [e for t, e in self.equity if t <= market_time]
        return rows[-1] if rows else None

    async def log_event(self, account_id, kind, message, data=None, market_time=None):
        self.events.append((kind, message, data))


class MemoryOutbox:
    def __init__(self):
        self.events = []

    async def publish(self, topic, payload, at):
        self.events.append({"id": len(self.events) + 1, "topic": topic, "payload_json": payload, "at": at})

    async def outbox_pending(self, limit=100):
        return [e for e in self.events if not e.get("published_at")][:limit]

    async def last_topic_at(self, topic, formula_id):
        ats = [e["at"] for e in self.events if e["topic"] == topic and e["payload_json"].get("formula_id") == formula_id]
        return max(ats) if ats else None

    async def outbox_mark_published(self, ids, at):
        for e in self.events:
            if e["id"] in ids:
                e["published_at"] = at


class FakePanels:
    def __init__(self, panel):
        self.full = panel

    async def universe_at(self, at):
        return [{"symbol": s} for s in self.full.symbols]

    async def first_bar_time(self):
        return int(self.full.times[0])

    async def panel(self, start, end, symbols=None):
        rows = (self.full.times >= start) & (self.full.times <= end)
        cols = [self.full.symbols.index(s) for s in (symbols or self.full.symbols) if s in self.full.symbols]
        return Panel(self.full.times[rows], tuple(self.full.symbols[c] for c in cols),
                     {k: v[rows][:, cols] for k, v in self.full.fields.items()}, self.full.universe[rows][:, cols])


class FakeFormulas:
    def __init__(self, formulas):
        self.formulas = formulas

    async def list(self, statuses, limit, offset):
        return [f for f in self.formulas if f.status in statuses][offset:offset + limit]


def make_formula(fid, text, status=PAPER, changed_at=START, score=1.0):
    return Formula(id=fid, formula_hash=f"h{fid}", formula=text, canonical=text, status=status,
                   generator="random", created_at=changed_at, status_changed_at=changed_at, score=score)


class TestPaperVenue(unittest.TestCase):
    def test_fill_with_slippage_fee_and_idempotent(self):
        repo = MemoryExecRepo()
        venue = PaperVenue(repo, ExecutionSettings(fee_pct=0.1, slippage_pct=1.0))
        order = Order("A", "buy", 2.0, False, "q1-1-A-i", 100.0)
        fill = run(venue.place_market(1, 1, order, 5))
        self.assertAlmostEqual(fill.price, 101.0)
        self.assertAlmostEqual(fill.fee, 2 * 101 * 0.001)
        again = run(venue.place_market(1, 1, order, 6))
        self.assertEqual(again, fill)
        self.assertEqual(run(repo.positions(1))["A"].qty, 2.0)
        sell = run(venue.place_market(1, 2, Order("A", "sell", 2.0, True, "q1-2-A-r", 110.0), 7))
        self.assertAlmostEqual(sell.price, 108.9)
        self.assertAlmostEqual(sell.realized_pnl, 2 * (108.9 - 101.0))


class TestGuards(unittest.TestCase):
    def ctx(self, **kw):
        base = dict(account={"kill_switch": False}, settings=ExecutionSettings(), max_turnover=0.5,
                    now=10 * HOUR_MS, latest_bar_time=9 * HOUR_MS - HOUR_MS, coverage=1.0, equity=1000.0,
                    equity_day_ago=1000.0, turnover_wanted=0.2, initial=False)
        return GuardContext(**{**base, **kw})

    def test_clean_context_passes(self):
        self.assertEqual(run_guards(self.ctx()), [])

    def test_kill_switch_halts_first(self):
        out = run_guards(self.ctx(account={"kill_switch": True}, coverage=0.1))
        self.assertEqual([(r.action, r.reason) for r in out], [("halt", "kill_switch")])

    def test_stale_data(self):
        self.assertEqual(run_guards(self.ctx(latest_bar_time=6 * HOUR_MS))[0].reason, "stale_data")
        self.assertEqual(run_guards(self.ctx(coverage=0.5))[0].reason, "stale_data")
        self.assertEqual(run_guards(self.ctx(latest_bar_time=None))[0].reason, "stale_data")

    def test_daily_loss_and_turnover_spike(self):
        self.assertEqual(run_guards(self.ctx(equity=970.0))[0].reason, "daily_loss")
        warn = run_guards(self.ctx(turnover_wanted=1.5))
        self.assertEqual([(r.action, r.reason) for r in warn], [("warn", "turnover_spike")])
        self.assertEqual(run_guards(self.ctx(turnover_wanted=1.5, initial=True)), [])


# ─────────── execution: rebalans end-to-end ───────────

NOW = START + 300 * DAY_MS + 5 * 60_000         # 00:05 dnia 300


class TestExecutionService(unittest.TestCase):
    def setUp(self):
        self.panel = synthetic_panel(days=320)
        self.repo = MemoryExecRepo()
        self.accounts = MemoryAccounts()
        self.outbox = MemoryOutbox()
        self.formulas = FakeFormulas([make_formula(1, "rank(trades)"), make_formula(2, "-rank(returns)"),
                                      make_formula(3, "rank(close)", status="validated")])

    def service(self, panel=None):
        return ExecutionService(FakePanels(panel or self.panel), self.formulas, self.accounts, self.repo,
                                lambda account, s: PaperVenue(self.repo, s.execution), outbox=self.outbox)

    def test_first_rebalance_builds_market_neutral_book(self):
        out = run(self.service().rebalance(dict(self.accounts.account), NOW))
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(out["formulas"], 2)                     # validated nie handluje
        positions = self.repo.positions_[1]
        prices = {s: self.panel.fields["close"][300 * 24 - 1, j] for j, s in enumerate(SYMBOLS)}
        net = sum(p.qty * prices[s] for s, p in positions.items())
        gross = sum(abs(p.qty) * prices[s] for s, p in positions.items())
        self.assertLess(abs(net) / gross, 0.05)
        self.assertLessEqual(gross / 10_000, PortfolioSettings().max_gross + 1e-6)
        target = self.repo.targets[(1, START + 300 * DAY_MS)]
        self.assertEqual({f["id"] for f in target["formulas"]}, {1, 2})
        self.assertAlmostEqual(sum(f["alpha"] for f in target["formulas"]), 1.0)
        # gotówka = start - opłaty (nic jeszcze nie zrealizowane)
        fees = sum(f.fee for f in self.repo.fills_.values())
        self.assertAlmostEqual(self.accounts.account["cash"], 10_000 - fees)
        self.assertEqual(len(self.accounts.equity), 1)

    def test_same_slot_is_not_repeated_and_resume_is_idempotent(self):
        svc = self.service()
        run(svc.rebalance(dict(self.accounts.account), NOW))
        fills = len(self.repo.fills_)
        again = run(svc.rebalance(dict(self.accounts.account), NOW + 60_000))
        self.assertEqual(again["status"], "already")
        # przerwany przebieg (status executing) wznowiony: zlecenia z tym samym client_order_id nie są powtarzane
        self.repo.rebalances_[1]["status"] = "executing"
        resumed = run(svc.rebalance(dict(self.accounts.account), NOW + 120_000))
        self.assertEqual(resumed["status"], "done")
        self.assertEqual(len(self.repo.fills_), fills)
        self.assertAlmostEqual(self.accounts.account["cash"], 10_000 - sum(f.fee for f in self.repo.fills_.values()))

    def test_next_day_charges_funding_and_limits_turnover(self):
        svc = self.service()
        run(svc.rebalance(dict(self.accounts.account), NOW))
        out = run(svc.rebalance(dict(self.accounts.account), NOW + DAY_MS))
        self.assertIn(out["status"], ("done", "partial"))
        self.assertNotEqual(out["funding"], 0.0)                  # 3 rozliczenia po stawce 0.0001
        self.assertLessEqual(out["turnover"], PortfolioSettings().max_turnover + 1e-9)
        p = self.repo.positions_[1]
        self.assertAlmostEqual(self.accounts.account["cash"], account_cash(self.accounts.account, p))

    def test_kill_switch_skips_without_orders(self):
        self.accounts.account["kill_switch"] = True
        out = run(self.service().rebalance(dict(self.accounts.account), NOW))
        self.assertEqual((out["status"], out["reason"]), ("skipped", "kill_switch"))
        self.assertEqual(self.repo.fills_, {})

    def test_stale_data_fails_and_alerts(self):
        # ostatnie 6 świec przed rebalansem bez danych (sync stoi) -> najnowsza cena ma ~6h
        stale = Panel(self.panel.times, self.panel.symbols, {k: v.copy() for k, v in self.panel.fields.items()},
                      self.panel.universe)
        for v in stale.fields.values():
            v[300 * 24 - 6:] = np.nan
        out = run(self.service(stale).rebalance(dict(self.accounts.account), NOW))
        self.assertEqual((out["status"], out["reason"]), ("failed", "stale_data"))
        self.assertEqual(self.outbox.events[0]["topic"], "stale_data")
        self.assertEqual(self.repo.fills_, {})

    def test_no_active_formulas_closes_positions(self):
        svc = self.service()
        run(svc.rebalance(dict(self.accounts.account), NOW))
        self.formulas.formulas = []
        out = run(svc.rebalance(dict(self.accounts.account), NOW + DAY_MS))
        self.assertEqual(out["reason"], "no_active_formulas")
        self.assertTrue(all(abs(p.qty) < 1e-12 for p in self.repo.positions_[1].values()))

    def test_drawdown_sets_kill_switch(self):
        self.accounts.account["peak_equity"] = 20_000.0
        run(self.service().rebalance(dict(self.accounts.account), NOW))
        self.assertTrue(self.accounts.account["kill_switch"])
        self.assertIn("kill_switch", [e["topic"] for e in self.outbox.events])

    def test_paper_account_tracks_model(self):
        """Paper wykonuje wagi docelowe po cenie zamknięcia (+ poślizg już w kapitale po handlu), więc zmiana
        kapitału w okresie = wynik wag modelu; rozjazd tylko z pominiętych drobnych zleceń i bazy kapitału."""
        svc = self.service()
        outs = [run(svc.rebalance(dict(self.accounts.account), NOW + d * DAY_MS)) for d in range(6)]
        self.assertIsNone(outs[0]["tracking"])                    # pierwszy rebalans - brak okresu
        for out in outs[1:]:
            tr = out["tracking"]
            self.assertIsNotNone(tr, out)
            self.assertNotEqual(tr["model_price"], 0.0)
            self.assertNotEqual(tr["model_funding"], 0.0)
            self.assertLess(abs(tr["diff"]), 2e-4, tr)
        self.assertNotIn("tracking.divergence", [e["topic"] for e in self.outbox.events])
        report = run(svc.tracking(1, 30))
        self.assertEqual(report["summary"]["periods"], 5)
        self.assertGreater(report["summary"]["correlation"], 0.99)
        self.assertEqual([r["at"] for r in report["series"]], sorted(r["at"] for r in report["series"]))

    def test_lost_money_outside_the_model_alerts(self):
        """Kapitał ucieka poza modelem (np. błąd księgowania opłat) -> po min_periods okresach alert."""
        svc = self.service()
        for d in range(5):
            if d:
                sym = next(iter(self.repo.positions_[1]))
                # 0,8% kapitału znika w każdym okresie (poniżej dziennego limitu straty 2%, powyżej progu 0,5%)
                self.repo.positions_[1][sym].fees += 80.0
            out = run(svc.rebalance(dict(self.accounts.account), NOW + d * DAY_MS))
            self.assertEqual(out["status"], "done", out)
        alerts = [e for e in self.outbox.events if e["topic"] == "tracking.divergence"]
        self.assertEqual(len(alerts), 2)                          # okresy 3 i 4 (min_periods = 3)
        self.assertGreater(alerts[0]["payload_json"]["mean_abs_diff_pct"], 0.7)
        self.assertIn("tracking_divergence", [k for k, _, _ in self.accounts.events])

    def test_skipped_previous_rebalance_is_not_tracked(self):
        svc = self.service()
        self.accounts.account["kill_switch"] = True
        run(svc.rebalance(dict(self.accounts.account), NOW))
        self.accounts.account["kill_switch"] = False
        out = run(svc.rebalance(dict(self.accounts.account), NOW + DAY_MS))
        self.assertIsNone(out["tracking"])

    def test_settings_roundtrip(self):
        s = FormulaAccountSettings.from_dict({"max_weight": 0.05, "fee_pct": 0.02, "formula_statuses": ["live"],
                                              "unknown": 1})
        self.assertEqual((s.portfolio.max_weight, s.execution.fee_pct, s.formula_statuses), (0.05, 0.02, ("live",)))
        self.assertEqual(FormulaAccountSettings.from_dict(s.as_dict()), s)


class TestTracking(unittest.TestCase):
    def panel(self):
        times = START + np.arange(48) * HOUR_MS
        close = np.column_stack([np.full(48, 100.0), np.full(48, 50.0)])
        close[30:, 0] = 110.0                                     # A +10%, B bez zmian
        funding = np.zeros((48, 2))
        settle = np.flatnonzero((times + HOUR_MS) % (8 * HOUR_MS) == 0)
        funding[settle] = 0.001
        fields = {"close": close, "funding": funding}
        return Panel(times, ("A", "B"), fields, np.ones((48, 2), dtype=bool))

    def test_model_return_price_and_funding(self):
        p = self.panel()
        prev_at, at = int(p.times[24]), int(p.times[47]) + HOUR_MS
        tr = period_tracking({"A": 0.5, "B": -0.5}, p, int(p.times[23]), 47, prev_at, at, 1000.0, 1040.0)
        self.assertAlmostEqual(tr["model_price"], 0.05)
        settle = np.flatnonzero((p.times + HOUR_MS > prev_at) & (p.times + HOUR_MS <= at)
                                & ((p.times + HOUR_MS) % (8 * HOUR_MS) == 0))
        # ekspozycja w chwili rozliczenia: A po wzroście do 110 waży 1,1 x więcej, B stoi
        a_rel = (p.fields["close"][settle, 0] / 100.0).sum()
        self.assertAlmostEqual(tr["model_funding"], -0.5 * 0.001 * a_rel + 0.5 * 0.001 * len(settle))
        self.assertAlmostEqual(tr["realized"], 0.04)
        self.assertAlmostEqual(tr["diff"], 0.04 - tr["model"])
        long_only = period_tracking({"A": 1.0}, p, int(p.times[23]), 47, prev_at, at, 1000.0, 1000.0)
        self.assertAlmostEqual(long_only["model_funding"], -0.001 * a_rel)
        self.assertLess(long_only["model_funding"], -0.001 * len(settle))      # więcej niż przy stałej wadze

    def test_funding_matches_backtest_and_paper(self):
        """Ta sama pozycja (stała ilość), zmienna cena, kilka rozliczeń, long i short: backtest, paper
        i tracking naliczają ten sam funding."""
        from src.quant.research import run_backtest
        from src.quant.risk import RiskSettings
        p = synthetic_panel(days=30, funding=0.0)
        T, H = len(p.times), 24
        hours = (p.times // HOUR_MS + 1) % 24
        settled = np.full((T, len(SYMBOLS)), np.nan)
        for j in (0, 11):                                            # short (dół rankingu) i long (góra)
            settled[hours % 8 == 0, j] = np.where(np.arange(T)[hours % 8 == 0] % 3 == 0, 0.002, -0.0007)
        panel = Panel(p.times, p.symbols, {**p.fields, "funding_settled": settled}, p.universe)
        score = np.tile(np.arange(len(SYMBOLS), dtype=float), (T, 1))
        r = run_backtest(score, panel, BacktestSettings(risk=RiskSettings(factors=())))
        i = 5
        t = int(np.searchsorted(panel.times, r.times[i])) - 1         # świeca sygnału
        entry = panel.fields["open"][t + 1]
        start, end = int(r.times[i]), int(r.times[i]) + H * HOUR_MS
        self.assertTrue(r.held[i, 11] > 0 > r.held[i, 0])
        equity = 1000.0
        positions = {SYMBOLS[j]: Position(SYMBOLS[j], qty=r.held[i, j] * equity / entry[j], avg_price=entry[j])
                     for j in (0, 11)}
        paper = ExecutionService._funding(panel, positions, start, end)
        weights = {SYMBOLS[j]: float(r.held[i, j]) for j in (0, 11)}
        model = period_tracking(weights, panel, int(panel.times[t]), t + H, start, end, equity, equity)
        backtest = -sum(r.held[i, j] * np.nansum(settled[t + 1:t + 1 + H, j]
                                                  * panel.fields["close"][t + 1:t + 1 + H, j] / entry[j])
                        for j in (0, 11))
        self.assertAlmostEqual(sum(paper.values()) / equity, backtest, places=12)
        self.assertAlmostEqual(model["model_funding"], backtest, places=12)
        # tylko kolumny 0 i 11 mają rozliczenia, więc to cały funding rebalansu w backteście
        self.assertAlmostEqual(r.funding[i], backtest, places=12)

    def test_missing_inputs(self):
        p = self.panel()
        self.assertIsNone(period_tracking({"A": 1.0}, p, None, 47, 0, 1, 1000.0, 1000.0))
        self.assertIsNone(period_tracking({"A": 1.0}, p, 123, 47, 0, 1, 1000.0, 1000.0))   # świeca spoza panelu
        self.assertIsNone(period_tracking({"A": 1.0}, p, int(p.times[0]), 47, 0, 1, None, 1000.0))
        tr = period_tracking({"Z": 1.0}, p, int(p.times[0]), 47, 0, 1, 1000.0, 1000.0)
        self.assertEqual(tr["missing"], ["Z"])

    def test_divergence_window(self):
        s = TrackingSettings(window=4, alert_pct=0.5, min_periods=3)
        self.assertIsNone(divergence([0.01, 0.01], s))                     # za mało okresów
        self.assertIsNone(divergence([0.001, -0.002, 0.003, None], s))
        alert = divergence([0.0, 0.0, 0.01, -0.01, 0.02, 0.0], s)       # ostatnie 4: |.| średnio 1%
        self.assertAlmostEqual(alert["mean_abs_diff_pct"], 1.0)
        self.assertAlmostEqual(alert["cumulative_diff_pct"], 2.0)

    def test_summary(self):
        rows = [{"model": m, "realized": r} for m, r in ((0.01, 0.009), (-0.02, -0.021), (0.03, 0.031))]
        s = tracking_summary(rows)
        self.assertAlmostEqual(s["model_total"], 1.01 * 0.98 * 1.03 - 1)
        self.assertGreater(s["correlation"], 0.99)
        self.assertEqual(tracking_summary([])["periods"], 0)


# ─────────── monitor ───────────

class TestMonitorRules(unittest.TestCase):
    def test_ic_rule(self):
        s = MonitorSettings()
        rng = np.random.default_rng(0)
        bad = list(rng.normal(-0.03, 0.05, 30))
        self.assertIsNotNone(ic_rule(bad, s))
        self.assertIsNone(ic_rule(bad[:10], s))                   # za krótko
        self.assertIsNone(ic_rule(list(rng.normal(0.03, 0.05, 30)), s))

    def test_drawdown_rule_and_max_drawdown(self):
        self.assertAlmostEqual(max_drawdown([0.1, -0.5, 0.2]), -0.5)
        s = MonitorSettings()
        losing = [-0.02] * 20
        self.assertIsNotNone(drawdown_rule(losing, 0.01, s))     # -33% vs 3*1%*sqrt(20)=13%
        self.assertIsNone(drawdown_rule(losing, 0.05, s))
        self.assertIsNone(drawdown_rule(losing, None, s))

    def test_correlation_keeps_better(self):
        victims = correlation_victims({(1, 2): 0.9, (2, 3): 0.95, (1, 3): 0.2}, {1: 2.0, 2: 1.0, 3: 1.5}, 0.85)
        self.assertEqual(set(victims), {2})                       # 2 przegrywa z 3, potem nie wypycha 1
        tie = correlation_victims({(4, 5): -0.9}, {4: None, 5: None}, 0.85)
        self.assertEqual(set(tie), {5})

    def test_realized_icir(self):
        self.assertIsNone(realized_icir([0.1] * 5, 10))
        self.assertGreater(realized_icir([0.02, 0.04] * 10, 10), 0)


class MemoryMonitorRepo:
    def __init__(self):
        self.rows = {}

    async def upsert_daily(self, formula_id, rows):
        for r in rows:
            self.rows.setdefault(formula_id, {})[r["day"]] = dict(r)

    async def daily(self, formula_id, since=None):
        return [self.rows[formula_id][d] for d in sorted(self.rows.get(formula_id, {}))
                if since is None or d >= since]

    async def first_day(self, formula_id):
        days = self.rows.get(formula_id)
        return min(days) if days else None


class TestMonitorService(unittest.TestCase):
    def setUp(self):
        self.panel = synthetic_panel(days=320)
        self.registry_repo = MemoryRegistryRepo()
        paper_start = START + 240 * DAY_MS
        good = make_formula(1, "rank(trades)", changed_at=paper_start, score=2.0)
        bad = make_formula(2, "-rank(trades)", changed_at=paper_start, score=1.0)
        live_bad = make_formula(3, "-rank(ts_mean(trades, 24))", status=LIVE, changed_at=paper_start, score=0.5)
        good.metrics = {"dev": {"rank_ic_mean": 0.05, "sharpe_net": 2.0}}
        for f in (good, bad, live_bad):
            self.registry_repo.rows[f.id] = f
        self.registry = RegistryService(self.registry_repo, None, RegistrySettings())
        self.repo = MemoryMonitorRepo()
        self.outbox = MemoryOutbox()
        self.monitor = MonitorService(FakePanels(self.panel), self.registry, self.repo, BacktestSettings(),
                                      MonitorSettings(lookback_days=300), self.outbox)

    def test_run_records_days_and_applies_rules(self):
        out = run(self.monitor.run(NOW))
        self.assertGreaterEqual(out["days_updated"][1], 55)
        self.assertTrue(all(d >= START + 240 * DAY_MS for d in self.repo.rows[1]))
        self.assertEqual(self.registry_repo.rows[1].status, PAPER)
        self.assertEqual(self.registry_repo.rows[2].status, RETIRED)          # paper: automatycznie
        self.assertEqual(self.registry_repo.rows[3].status, LIVE)             # live: tylko sugestia
        self.assertEqual([s["id"] for s in out["suggested"]], [3])
        self.assertEqual(self.outbox.events[-1]["topic"], "formula.retire_suggested")

    def test_live_retire_suggestion_repeats_weekly_not_daily(self):
        topic = "formula.retire_suggested"
        run(self.monitor.run(NOW))
        out = run(self.monitor.run(NOW + DAY_MS))
        self.assertEqual(out["suggested"][0]["alerted"], False)
        self.assertEqual(sum(e["topic"] == topic for e in self.outbox.events), 1)
        run(self.monitor.run(NOW + 7 * DAY_MS))
        self.assertEqual(sum(e["topic"] == topic for e in self.outbox.events), 2)

    def test_icirs_and_report(self):
        run(self.monitor.run(NOW))
        icirs = run(self.monitor.icirs([1, 2]))
        self.assertGreater(icirs[1], 0)
        self.assertLess(icirs[2], 0)
        report = run(self.monitor.report(include_retired=True))
        item = next(i for i in report["formulas"] if i["id"] == 1)
        self.assertGreater(item["real"]["rank_ic_mean"], 0)
        self.assertIsNotNone(item["real_vs_dev_rank_ic"])
        self.assertEqual(report["summary"]["formulas"], 3)

    def test_correlated_paper_formulas_keep_better(self):
        twin = make_formula(4, "rank(ts_mean(trades, 2))", changed_at=START + 299 * DAY_MS, score=0.1)
        self.registry_repo.rows[4] = twin
        out = run(self.monitor.run(NOW))
        self.assertEqual(self.registry_repo.rows[4].status, RETIRED)
        self.assertIn(4, [r["id"] for r in out["retired"]])
        self.assertEqual(self.registry_repo.rows[1].status, PAPER)


class TestAlerts(unittest.TestCase):
    def test_dispatch_marks_published_only_when_sent(self):
        outbox = MemoryOutbox()
        run(outbox.publish("formula.retired", {"formula_id": 1, "formula": "rank(x)", "from_status": "paper",
                                               "to_status": "retired", "reason": "ic"}, START))
        run(outbox.publish("stale_data", {"account_id": 1, "coverage": 0.5}, START))
        waiting = run(AlertDispatcher(outbox, None, ["a@x"]).dispatch(START))
        self.assertEqual((waiting["sent"], waiting["configured"]), (0, False))
        sent = []
        dispatcher = AlertDispatcher(outbox, lambda to, s, b, h: sent.append((to, s, b, h)), ["a@x", "b@x"],
                                     app_url="https://app.example")
        out = run(dispatcher.dispatch(START))
        self.assertEqual(out["sent"], 2)
        self.assertIn("formula retired", sent[0][1])
        self.assertIn("coverage=0.5", sent[0][2])
        self.assertIn("<!DOCTYPE html>", sent[0][3])
        self.assertIn("https://app.example", sent[0][3])
        self.assertEqual(run(outbox.outbox_pending()), [])

    def test_render_subject_and_html(self):
        mail = render([
            {"id": 1, "topic": "rebalance.failed", "at": START, "payload_json": {"account_id": 2, "error": "<b>x</b>"}},
            {"id": 2, "topic": "formula.retire_suggested", "at": START,
             "payload_json": {"formula_id": 7, "formula": "rank(trades)", "reason": "ic t=-1.4"}},
        ])
        self.assertIn("rebalance failed", mail["subject"])
        self.assertIn("Wzór #7", mail["html"])
        self.assertIn("rank(trades)", mail["html"])
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", mail["html"])      # autoescape: payload nie wstrzyknie HTML-a
        self.assertNotIn("<b>x</b>", mail["html"])


if __name__ == "__main__":
    unittest.main()
