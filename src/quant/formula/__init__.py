"""
formula - DSL wzorów (docs/design/quant-formula-engine.md, sekcje 4 i 20.2), faza F1.

Czysty moduł: zero importów z reszty projektu (tylko numpy), przyszła wspólna biblioteka dla serwisów
alpha-research i portfolio-execution. Wzór to dane: tekst -> parse -> validate -> AST; nigdy eval/exec.
"""

from dataclasses import dataclass
from typing import Any, Dict

from .evaluator import evaluate
from .nodes import Call, Const, Node, Var
from .operators import OPERATORS
from .parser import parse
from .passes import Complexity, canonicalize, fingerprint, render, validate
from .random_gen import random_formula
from .spec import (DSL_VERSION, EXPONENTS, LIMITS, VARIABLE_LOOKBACK, VARIABLES, WINDOWS, FormulaError,
                   Limits)


@dataclass(frozen=True)
class CompiledFormula:
    text: str
    node: Node
    canonical: str
    fingerprint: str
    complexity: Complexity

    def as_dict(self) -> Dict[str, Any]:
        return {"formula": self.text, "canonical": self.canonical, "fingerprint": self.fingerprint,
                "dsl_version": DSL_VERSION, "warmup_hours": self.complexity.warmup,
                "complexity": {"nodes": self.complexity.nodes, "depth": self.complexity.depth,
                               "constants": self.complexity.constants}}


def compile_formula(text: str, limits: Limits = LIMITS) -> CompiledFormula:
    """Tekst -> zwalidowany wzór. FormulaError (z pozycją przy błędach składni) przy każdym problemie."""
    node = parse(text)
    complexity = validate(node, limits)
    return CompiledFormula(text=text, node=node, canonical=render(canonicalize(node)),
                           fingerprint=fingerprint(node), complexity=complexity)


def dsl_spec() -> Dict[str, Any]:
    """Specyfikacja DSL-a z rejestru operatorów - dla GET /quant/dsl i promptu LLM-a (jedno źródło)."""
    return {
        "dsl_version": DSL_VERSION,
        "variables": [{"name": n, "doc": d, "lookback": VARIABLE_LOOKBACK.get(n, 0)} for n, d in VARIABLES.items()],
        "operators": [
            {"name": o.name, "kind": o.kind, "args": [a.value for a in o.args], "doc": o.doc,
             "infix": o.infix, "min_window": o.min_window if o.kind == "ts" else None}
            for o in OPERATORS.values()
        ],
        "windows": list(WINDOWS),
        "exponents": list(EXPONENTS),
        "limits": {"max_nodes": LIMITS.max_nodes, "max_depth": LIMITS.max_depth,
                   "max_constants": LIMITS.max_constants},
        "semantics": [
            "every value at candle t uses only candles closed up to t; trades happen at the next candle open",
            "time-series operators (ts_*, delay, delta, ema) look back only; a NaN inside the window gives NaN",
            "cross-sectional operators (rank, zscore, demean, scale, winsorize) use only assets in the universe",
            "the result is a score per asset; higher = more long, lower = more short",
        ],
    }


__all__ = [
    "CompiledFormula", "compile_formula", "dsl_spec", "evaluate", "parse", "validate", "canonicalize",
    "fingerprint", "render", "random_formula", "Complexity", "FormulaError", "Limits", "LIMITS", "Node", "Var",
    "Const", "Call", "OPERATORS", "VARIABLES", "WINDOWS", "DSL_VERSION",
]
