"""Unit testy endpointów quant: DSL, research, rejestr, generator, konta wzorów (F4)."""

import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import controller_rest_domain_quant as quant_api
from src.auth import require_admin, require_auth
from src.quant.formula import OPERATORS


class TestFormulaApi(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(quant_api.router, prefix=quant_api.PREFIX)
        app.dependency_overrides[require_auth] = lambda: None
        app.dependency_overrides[require_admin] = lambda: None
        self.client = TestClient(app)

    def test_dsl_spec(self):
        body = self.client.get("/quant/dsl").json()
        self.assertEqual(len(body["operators"]), len(OPERATORS))
        self.assertEqual(body["dsl_version"], 1)

    def test_validate_ok(self):
        body = self.client.post("/quant/formulas/validate",
                                json={"formula": "rank(funding) - rank(ts_mean(returns, 24))"}).json()
        self.assertTrue(body["valid"])
        self.assertEqual(body["warmup_hours"], 24)
        self.assertEqual(len(body["fingerprint"]), 64)

    def test_validate_error_with_position(self):
        body = self.client.post("/quant/formulas/validate", json={"formula": "rank(close"}).json()
        self.assertFalse(body["valid"])
        self.assertEqual(body["error"]["pos"], 10)

    def test_too_long_is_rejected_by_schema(self):
        response = self.client.post("/quant/formulas/validate", json={"formula": "x" * 5000})
        self.assertEqual(response.status_code, 422)


class FakeResearchRepo:
    async def backtests(self, fingerprint):
        return [{"trial_id": 3, "period": "dev"}] if fingerprint == "abc" else []

    async def trial_stats(self):
        return {"trials": 2, "formulas": 2, "groups": [
            {"generator": "random", "outcome": "validated", "stage": "validation", "n": 1},
            {"generator": "random", "outcome": "rejected", "stage": "dev", "n": 1}]}


class TestResearchApi(unittest.TestCase):
    def setUp(self):
        from src.quant.research import ResearchService, ResearchSettings

        app = FastAPI()
        app.include_router(quant_api.router, prefix=quant_api.PREFIX)
        app.dependency_overrides[require_auth] = lambda: None
        app.dependency_overrides[require_admin] = lambda: None
        app.dependency_overrides[quant_api.get_research] = lambda: ResearchService(
            None, FakeResearchRepo(), ResearchSettings())
        self.client = TestClient(app)
        self.enqueued = []
        self._original = quant_api._enqueue
        quant_api._enqueue = lambda name, **kw: self.enqueued.append((name, kw)) or "task-1"

    def tearDown(self):
        quant_api._enqueue = self._original

    def test_backtest_validates_before_enqueue(self):
        bad = self.client.post("/quant/formulas/backtest", json={"formula": "rank(close"})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.enqueued, [])
        ok = self.client.post("/quant/formulas/backtest", json={"formula": "rank(close)"})
        self.assertEqual(ok.status_code, 202)
        self.assertEqual(ok.json()["task_id"], "task-1")
        self.assertEqual(self.enqueued[0][0], "backtest")

    def test_research_run_rejects_unknown_generator(self):
        self.assertEqual(self.client.post("/quant/research/runs", json={"generator": "llm"}).status_code, 422)
        self.assertEqual(self.client.post("/quant/research/runs", json={"generator": "random", "n": 10})
                         .status_code, 202)
        self.assertEqual(self.enqueued[0], ("research", {"generator": "random", "n": 10, "seed": None}))

    def test_backtests_404_and_stats(self):
        self.assertEqual(self.client.get("/quant/backtests/zzz").status_code, 404)
        self.assertEqual(self.client.get("/quant/backtests/abc").json()["trial_id"], 3)
        stats = self.client.get("/quant/trials/stats").json()
        self.assertEqual(stats["generators"]["random"], {"trials": 2, "validated": 1, "pass_rate": 0.5})


class TestRegistryApi(unittest.TestCase):
    def setUp(self):
        from src.quant.registry import RegistryService, RegistrySettings
        from tests.unit.test_quant_registry import FakeResearch, MemoryRegistryRepo, verdict

        self.registry = RegistryService(MemoryRegistryRepo(), FakeResearch(), RegistrySettings())
        import asyncio
        loop = asyncio.new_event_loop()
        loop.run_until_complete(self.registry.record_verdict(verdict("rank(close)")))
        loop.close()
        app = FastAPI()
        app.include_router(quant_api.router, prefix=quant_api.PREFIX)
        app.dependency_overrides[require_auth] = lambda: None
        app.dependency_overrides[require_admin] = lambda: None
        app.dependency_overrides[quant_api.get_registry] = lambda: self.registry
        self.client = TestClient(app)
        self.enqueued = []
        self._original = quant_api._enqueue
        quant_api._enqueue = lambda name, **kw: self.enqueued.append((name, kw)) or "task-2"

    def tearDown(self):
        quant_api._enqueue = self._original

    def test_list_trace_and_admin_errors(self):
        self.assertEqual(len(self.client.get("/quant/formulas?status=validated").json()["formulas"]), 1)
        self.assertEqual(self.client.get("/quant/formulas?status=live").json()["formulas"], [])
        self.assertEqual(self.client.get("/quant/formulas/1/trace").json()["events"][0]["kind"], "registered")
        self.assertEqual(self.client.get("/quant/formulas/9/trace").status_code, 404)
        # validated -> live nie jest dozwolone (tylko paper -> live)
        self.assertEqual(self.client.post("/quant/formulas/1/promote").status_code, 409)
        self.assertEqual(self.client.post("/quant/formulas/9/retire", json={}).status_code, 404)

    def test_manual_formula_and_generator_enqueue(self):
        self.assertEqual(self.client.post("/quant/formulas", json={"formula": "rank("}).status_code, 422)
        self.assertEqual(self.client.post("/quant/formulas", json={"formula": "rank(open)"}).status_code, 202)
        self.assertEqual(self.client.post("/quant/generator/run").status_code, 202)
        self.assertEqual(self.client.post("/quant/registry/promote").status_code, 202)
        self.assertEqual([name for name, _ in self.enqueued], ["manual", "generate", "promote"])


if __name__ == "__main__":
    unittest.main()


class FakeTradingTable:
    def __init__(self):
        self.created = []
        self.events = []
        self.accounts = []

    async def list_accounts(self, enabled_only=False):
        return list(self.accounts)

    async def create_account(self, name, exchange, starting_equity, entry_mode, risk, filters, strategy="setups"):
        self.created.append((name, exchange, starting_equity, risk, strategy))
        return {"id": 9, "name": name, "strategy": strategy, "risk_json": risk}

    async def log_event(self, account_id, kind, message, **kw):
        self.events.append(kind)


class FakeDb:
    def __init__(self, table):
        self.table = table

    def get_factory(self):
        return self

    def get_trading_table(self):
        return self.table


class TestFormulaAccountsApi(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(quant_api.router, prefix=quant_api.PREFIX)
        app.dependency_overrides[require_auth] = lambda: None
        app.dependency_overrides[require_admin] = lambda: None
        self.table = FakeTradingTable()
        app.dependency_overrides[quant_api.get_db] = lambda: FakeDb(self.table)
        self.client = TestClient(app)
        self.enqueued = []
        self._original = quant_api._enqueue
        quant_api._enqueue = lambda name, **kw: self.enqueued.append((name, kw)) or "task-2"

    def tearDown(self):
        quant_api._enqueue = self._original

    def test_create_formula_account_with_defaults_and_override(self):
        r = self.client.post("/quant/accounts", json={"name": "alpha", "starting_equity": 5000,
                                                      "settings": {"max_weight": 0.05}})
        self.assertEqual(r.status_code, 201, r.text)
        name, exchange, equity, risk, strategy = self.table.created[0]
        self.assertEqual((name, exchange, equity, strategy), ("alpha", "paper", 5000, "formula"))
        self.assertEqual(risk["max_weight"], 0.05)
        self.assertEqual(risk["target_vol_annual"], 0.2)
        self.assertEqual(self.table.events, ["account_created"])

    def test_unknown_settings_rejected(self):
        r = self.client.post("/quant/accounts", json={"name": "x", "settings": {"hedge_mode": True}})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.table.created, [])

    def test_unknown_risk_factor_rejected(self):
        r = self.client.post("/quant/accounts", json={"name": "x", "settings": {"neutralize": ["moon_phase"]}})
        self.assertEqual(r.status_code, 422)
        self.assertIn("moon_phase", r.json()["detail"])
        self.assertEqual(self.table.created, [])

    def test_risk_factors_listed(self):
        body = self.client.get("/quant/risk/factors").json()
        self.assertIn("market", [f["name"] for f in body["factors"]])
        self.assertEqual(body["default"], ["market"])

    def test_rebalance_and_monitor_enqueue(self):
        self.assertEqual(self.client.post("/quant/rebalance").status_code, 202)
        self.assertEqual(self.client.post("/quant/monitor").status_code, 202)
        self.assertEqual([n for n, _ in self.enqueued], ["rebalance", "monitor"])


class TestTestnetFormulaAccountApi(TestFormulaAccountsApi):
    def setUp(self):
        super().setUp()
        self._balance = quant_api._exchange_balance

        async def balance(exchange):
            return 7_500.0

        quant_api._exchange_balance = balance

    def tearDown(self):
        quant_api._exchange_balance = self._balance
        super().tearDown()

    def test_testnet_account_starts_from_wallet_balance(self):
        r = self.client.post("/quant/accounts", json={"name": "tn", "exchange": "binance_futures_testnet",
                                                      "settings": {"leverage": 3}})
        self.assertEqual(r.status_code, 201, r.text)
        name, exchange, equity, risk, strategy = self.table.created[0]
        self.assertEqual((exchange, equity, strategy, risk["leverage"]), ("binance_futures_testnet", 7_500.0, "formula", 3))

    def test_exchange_must_be_free_and_mainnet_disabled(self):
        self.table.accounts = [{"id": 4, "exchange": "binance_futures_testnet", "strategy": "setups"}]
        r = self.client.post("/quant/accounts", json={"name": "tn", "exchange": "binance_futures_testnet"})
        self.assertEqual(r.status_code, 409)
        r = self.client.post("/quant/accounts", json={"name": "mn", "exchange": "binance_futures"})
        self.assertEqual(r.status_code, 422)
        r = self.client.post("/quant/accounts", json={"name": "lv", "settings": {"leverage": 20}})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.table.created, [])
