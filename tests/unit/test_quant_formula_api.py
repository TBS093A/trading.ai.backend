"""Unit testy endpointów DSL-a: GET /quant/dsl i POST /quant/formulas/validate."""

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


if __name__ == "__main__":
    unittest.main()
