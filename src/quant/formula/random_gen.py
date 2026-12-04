"""
Losowe, poprawne wzory z tej samej gramatyki co LLM. Dwa zastosowania:
- test braku look-ahead (tysiące różnych drzew przez ewaluator),
- baseline generatora w fazie F3: czy LLM przechodzi sito częściej niż losowanie.
"""

import random
from typing import Callable, Dict, Sequence, Tuple

from .nodes import Call, Const, Node, Var
from .operators import OPERATORS
from .passes import first_error
from .spec import EXPONENTS, LIMITS, VARIABLES, WINDOWS, ArgType, Limits

_SCALARS: Dict[str, Callable[[random.Random], Tuple[float, ...]]] = {
    "clip": lambda rng: rng.choice([(-1.0, 1.0), (0.0, 1.0), (-3.0, 3.0)]),
    "winsorize": lambda rng: (rng.choice([2.0, 3.0]),),
}
_NUMERIC_CONSTANTS = (0.5, 1.0, 2.0)


def _gen(rng: random.Random, depth: int, windows: Sequence[int]) -> Node:
    if depth <= 1 or rng.random() < 0.25:
        return Var(rng.choice(sorted(VARIABLES)))
    spec = OPERATORS[rng.choice(sorted(OPERATORS))]
    scalars = iter(_SCALARS.get(spec.name, lambda r: ())(rng))
    args = []
    for kind in spec.args:
        if kind is ArgType.SERIES:
            args.append(_gen(rng, depth - 1, windows))
        elif kind is ArgType.NUMERIC:
            args.append(Const(rng.choice(_NUMERIC_CONSTANTS)) if rng.random() < 0.15
                        else _gen(rng, depth - 1, windows))
        elif kind is ArgType.WINDOW:
            args.append(Const(float(rng.choice([w for w in windows if w >= spec.min_window]))))
        elif kind is ArgType.EXPONENT:
            args.append(Const(rng.choice(EXPONENTS)))
        else:
            args.append(Const(next(scalars)))
    return Call(spec.name, tuple(args))


def random_formula(rng: random.Random, max_depth: int = 4, windows: Sequence[int] = WINDOWS,
                   limits: Limits = LIMITS, attempts: int = 200) -> Node:
    for _ in range(attempts):
        node = _gen(rng, max_depth, windows)
        if first_error(node, limits) is None:
            return node
    raise RuntimeError("no valid random formula found")
