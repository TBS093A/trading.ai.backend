"""
Ewaluator (Interpreter) wzoru na panelu T x N.

Wejście to dowolny obiekt z atrybutami fields (nazwa -> ndarray [T, N]; pola świec + "funding"),
universe (bool [T, N]) i symbols (krotka nazw kolumn) - np. market_data.Panel; moduł formula nie
importuje nic z projektu. Wynik: float64 [T, N], NaN poza uniwersum.

Memoizacja poddrzew: przekazany słownik cache jest współdzielony między wzorami liczonymi na tym
samym panelu (wspólne fragmenty, np. ts_std(returns, 24), liczą się raz). Wyniki z cache nie są
modyfikowane - operatory zawsze zwracają nowe tablice.
"""

from typing import Any, Dict, Optional

import numpy as np

from .nodes import Const, Node, Var
from .operators import OPERATORS, EvalContext, _rolling_var, op_delay, op_ts_cov
from .spec import MARKET_SYMBOL, RESID_BETA_SHRINK, RESID_BETA_WINDOW, ArgType, FormulaError
from .passes import subtree_key


def _variable(name: str, inputs: Any, cache: Dict[str, np.ndarray]) -> np.ndarray:
    key = f"$var:{name}"
    if key in cache:
        return cache[key]
    fields = inputs.fields
    if name == "returns":
        close = fields["close"]
        value = close / op_delay(None, close, 1) - 1.0
    elif name == "taker_buy_ratio":
        qv = fields["quote_volume"]
        value = np.where(qv > 0, fields["taker_buy_quote_volume"] / np.where(qv > 0, qv, 1.0), np.nan)
    elif name == "btc_returns":
        returns = _variable("returns", inputs, cache)
        symbols = list(inputs.symbols)
        if MARKET_SYMBOL in symbols:
            column = returns[:, symbols.index(MARKET_SYMBOL)][:, None]
            value = np.broadcast_to(column, returns.shape).copy()
        else:
            value = np.full(returns.shape, np.nan)
    elif name == "resid_returns":
        # r - beta * r_btc, beta = cov / var z ostatnich RESID_BETA_WINDOW świec (tylko wstecz), ściągnięta do 1
        returns = _variable("returns", inputs, cache)
        market = _variable("btc_returns", inputs, cache)
        var = _rolling_var(market, RESID_BETA_WINDOW)[1]
        cov = op_ts_cov(None, returns, market, RESID_BETA_WINDOW)
        beta = np.where(var > 0, cov / np.where(var > 0, var, 1.0), np.nan)
        beta = (1 - RESID_BETA_SHRINK) * beta + RESID_BETA_SHRINK
        value = returns - beta * market
    elif name in fields:
        value = np.asarray(fields[name], dtype=float)
    else:
        raise FormulaError(f"variable {name!r} is not available in the input panel")
    cache[key] = value
    return value


def _eval(node: Node, inputs: Any, ctx: EvalContext, cache: Dict[str, np.ndarray]):
    if isinstance(node, Const):
        return node.value
    if isinstance(node, Var):
        return _variable(node.name, inputs, cache)
    key = subtree_key(node)
    if key in cache:
        return cache[key]
    spec = OPERATORS[node.op]
    args = []
    for arg, kind in zip(node.args, spec.args):
        if kind is ArgType.WINDOW:
            args.append(int(arg.value))
        elif kind in (ArgType.EXPONENT, ArgType.SCALAR):
            args.append(float(arg.value))
        else:
            args.append(_eval(arg, inputs, ctx, cache))
    result = np.asarray(spec.impl(ctx, *args), dtype=float)
    cache[key] = result
    return result


def evaluate(node: Node, inputs: Any, cache: Optional[Dict[str, np.ndarray]] = None) -> np.ndarray:
    """Wzór (zwalidowany) -> score [T, N], NaN poza uniwersum."""
    cache = {} if cache is None else cache
    universe = np.asarray(inputs.universe, dtype=bool)
    with np.errstate(all="ignore"):
        result = _eval(node, inputs, EvalContext(universe), cache)
    result = np.broadcast_to(np.asarray(result, dtype=float), universe.shape)
    return np.where(universe, result, np.nan)
