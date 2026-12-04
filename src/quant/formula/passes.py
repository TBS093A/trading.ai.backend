"""
Przebiegi po drzewie wzoru (każdy to osobna funkcja, match na typie węzła):

- validate     - nazwy, typy argumentów, okna, stałe, limity złożoności; zwraca Complexity z warmupem
- canonicalize - postać kanoniczna: spłaszczone i posortowane add / mul, posortowane min / max,
                 znormalizowane stałe; dwa wzory różniące się tylko kolejnością dają ten sam fingerprint
- render       - tekst DSL (parse(render(n)) == n)
- fingerprint  - sha256 postaci kanonicznej z wersją DSL-a
"""

import hashlib
from dataclasses import dataclass
from typing import List, Optional

from .nodes import Call, Const, Node, Var
from .operators import OPERATORS
from .spec import (DSL_VERSION, EXPONENTS, LIMITS, VARIABLE_LOOKBACK, VARIABLES, WINDOWS, ArgType, FormulaError,
                   Limits)


@dataclass(frozen=True)
class Complexity:
    nodes: int
    depth: int
    constants: int
    warmup: int          # świece historii potrzebne do pierwszej wartości (0 = od pierwszej świecy)


@dataclass(frozen=True)
class _Info:
    series: bool         # wyrażenie T x N (False = stała)
    nodes: int
    depth: int
    constants: int
    warmup: int


def _const_value(node: Node, what: str, op: str) -> float:
    if not isinstance(node, Const):
        raise FormulaError(f"{op}: {what} must be a number, got an expression")
    return node.value


def _check(node: Node) -> _Info:
    if isinstance(node, Var):
        if node.name not in VARIABLES:
            if node.name in OPERATORS:
                raise FormulaError(f"{node.name} is an operator - call it with arguments: {node.name}(...)")
            raise FormulaError(f"unknown variable {node.name!r}; available: {', '.join(VARIABLES)}")
        return _Info(True, 1, 1, 0, VARIABLE_LOOKBACK.get(node.name, 0))
    if isinstance(node, Const):
        return _Info(False, 1, 1, 0, 0)

    spec = OPERATORS.get(node.op)
    if spec is None:
        raise FormulaError(f"unknown operator {node.op!r}")
    if len(node.args) != len(spec.args):
        raise FormulaError(f"{node.op} takes {len(spec.args)} argument(s), got {len(node.args)}")

    nodes, depth, constants, warmup, any_series = 1, 0, 0, 0, False
    window, scalars = None, []
    for arg, kind in zip(node.args, spec.args):
        if kind in (ArgType.SERIES, ArgType.NUMERIC):
            info = _check(arg)
            if kind is ArgType.SERIES and not info.series:
                raise FormulaError(f"{node.op}: argument must be an expression of variables, not a number")
            any_series |= info.series
            constants += info.constants + (0 if info.series else 1)
            nodes, depth, warmup = nodes + info.nodes, max(depth, info.depth), max(warmup, info.warmup)
            continue
        nodes, depth = nodes + 1, max(depth, 1)
        if kind is ArgType.WINDOW:
            d = _const_value(arg, "window", node.op)
            if d not in WINDOWS or d < spec.min_window:
                allowed = [w for w in WINDOWS if w >= spec.min_window]
                raise FormulaError(f"{node.op}: window must be one of {allowed}, got {d:g}")
            window = int(d)
        elif kind is ArgType.EXPONENT:
            k = _const_value(arg, "exponent", node.op)
            if k not in EXPONENTS:
                raise FormulaError(f"{node.op}: exponent must be one of {list(EXPONENTS)}, got {k:g}")
        else:
            scalars.append(_const_value(arg, "parameter", node.op))
            constants += 1

    if not any_series:
        raise FormulaError(f"{node.op}: constant expression - at least one argument must use a variable")
    if spec.check_scalars and scalars:
        problem = spec.check_scalars(tuple(scalars))
        if problem:
            raise FormulaError(problem)
    if spec.lookback and window is not None:
        warmup += spec.lookback(window)
    return _Info(True, nodes, depth + 1, constants, warmup)


def validate(node: Node, limits: Limits = LIMITS) -> Complexity:
    info = _check(node)
    if not info.series:
        raise FormulaError("the formula must use at least one variable (a number alone is not a signal)")
    if info.nodes > limits.max_nodes:
        raise FormulaError(f"too complex: {info.nodes} nodes, the limit is {limits.max_nodes}")
    if info.depth > limits.max_depth:
        raise FormulaError(f"too deep: depth {info.depth}, the limit is {limits.max_depth}")
    if info.constants > limits.max_constants:
        raise FormulaError(f"too many numeric constants: {info.constants}, the limit is {limits.max_constants}")
    return Complexity(nodes=info.nodes, depth=info.depth, constants=info.constants, warmup=info.warmup)


# ─────────── render ───────────

def format_number(value: float) -> str:
    """12 cyfr znaczących - 0.1 + 0.2 i 0.3 dają ten sam tekst (i ten sam fingerprint)."""
    return f"{value:.12g}"


def render(node: Node) -> str:
    if isinstance(node, Var):
        return node.name
    if isinstance(node, Const):
        return f"({format_number(node.value)})" if node.value < 0 else format_number(node.value)
    spec = OPERATORS.get(node.op)
    if spec and spec.infix:
        if len(node.args) == 1:
            return f"(-{render(node.args[0])})"
        return f"({render(node.args[0])} {spec.infix} {render(node.args[1])})"
    return f"{node.op}({', '.join(render(a) for a in node.args)})"


# ─────────── kanonizacja ───────────

def _flatten(node: Node, op: str) -> List[Node]:
    if isinstance(node, Call) and node.op == op:
        return [x for a in node.args for x in _flatten(a, op)]
    return [node]


def canonicalize(node: Node) -> Node:
    if isinstance(node, Const):
        return Const(float(format_number(node.value)))
    if isinstance(node, Var):
        return node
    spec = OPERATORS.get(node.op)
    if spec and spec.associative and spec.commutative:
        operands = sorted((canonicalize(a) for a in _flatten(node, node.op)), key=render)
        out = operands[0]
        for operand in operands[1:]:
            out = Call(node.op, (out, operand))
        return out
    args = tuple(canonicalize(a) for a in node.args)
    if spec and spec.commutative:
        args = tuple(sorted(args, key=render))
    return Call(node.op, args)


def fingerprint(node: Node) -> str:
    return hashlib.sha256(f"dsl{DSL_VERSION}:{render(canonicalize(node))}".encode()).hexdigest()


def subtree_key(node: Node) -> str:
    """Klucz memoizacji poddrzewa (bez kanonizacji - tani i wystarczający w ramach jednego wzoru)."""
    return render(node)


def first_error(node: Node, limits: Optional[Limits] = None) -> Optional[str]:
    try:
        validate(node, limits or LIMITS)
        return None
    except FormulaError as e:
        return e.message
