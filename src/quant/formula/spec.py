"""
Specyfikacja DSL-a: typy argumentów, okna, limity, zmienne. Rejestr operatorów jest w operators.py.

Komunikaty błędów DSL-a są po angielsku - trafiają do LLM-a (informacja zwrotna) i do frontu.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, Optional, Tuple

DSL_VERSION = 1

# Okna w godzinach (świece 1h): doba, tydzień, miesiąc... Mniej swobody = mniej dopasowania do szumu.
WINDOWS: Tuple[int, ...] = (1, 2, 3, 6, 12, 24, 48, 72, 168, 336, 720)
EXPONENTS: Tuple[float, ...] = (0.5, 2.0, 3.0)
MAX_FORMULA_LENGTH = 2000


class ArgType(str, Enum):
    SERIES = "series"        # wyrażenie T x N
    NUMERIC = "numeric"      # wyrażenie T x N albo stała liczbowa
    WINDOW = "window"        # stała z WINDOWS
    EXPONENT = "exponent"    # stała z EXPONENTS
    SCALAR = "scalar"        # stała liczbowa (zakres sprawdza operator)


@dataclass(frozen=True)
class Limits:
    max_nodes: int = 30
    max_depth: int = 7
    max_constants: int = 3   # stałe w pozycjach NUMERIC / SCALAR (okna i wykładniki się nie liczą)


LIMITS = Limits()


@dataclass(frozen=True)
class OperatorSpec:
    name: str
    kind: str                                    # elementwise | ts | cs
    args: Tuple[ArgType, ...]
    impl: Callable
    doc: str
    infix: Optional[str] = None                  # symbol dla operatorów binarnych / unarnego minusa
    commutative: bool = False
    associative: bool = False
    min_window: int = 2                          # ts: okno 1 nie ma sensu (poza delay/delta)
    lookback: Optional[Callable[[int], int]] = None   # ts: ile świec wstecz potrzeba dla okna d
    check_scalars: Optional[Callable[[Tuple[float, ...]], Optional[str]]] = None


# Zmienne wejściowe (liście drzewa) i ich opis; lookback = świece wstecz potrzebne do wartości.
VARIABLES: Dict[str, str] = {
    "open": "open price of the 1h candle",
    "high": "high price",
    "low": "low price",
    "close": "close price",
    "volume": "volume in the base asset",
    "quote_volume": "volume in USDT",
    "trades": "number of trades",
    "taker_buy_ratio": "share of USDT volume bought by aggressive takers (0..1)",
    "returns": "close / delay(close, 1) - 1",
    "funding": "last settled funding rate (forward-filled)",
    "btc_returns": "BTC hourly return, the same value in every column (market context)",
    "resid_returns": "hourly return minus beta * btc_returns, beta from the last 720 candles (shrunk toward 1); "
                     "the asset-specific part of the move - use for residual momentum / reversal",
}
RESID_BETA_WINDOW = 720
RESID_BETA_SHRINK = 1 / 3          # jak risk.RiskSettings.beta_shrink (Blume): beta_adj = 2/3 beta + 1/3
VARIABLE_LOOKBACK: Dict[str, int] = {"returns": 1, "btc_returns": 1, "resid_returns": RESID_BETA_WINDOW}
MARKET_SYMBOL = "BTCUSDT"


class FormulaError(ValueError):
    def __init__(self, message: str, pos: Optional[int] = None):
        self.message, self.pos = message, pos
        super().__init__(message if pos is None else f"{message} (at {pos})")

    def as_dict(self) -> Dict:
        return {"message": self.message, "pos": self.pos}
