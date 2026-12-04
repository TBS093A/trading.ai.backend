"""Ustawienia modułu research (zmienne środowiskowe QUANT_*; wszystkie mają wartości domyślne)."""

import os
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

from ..portfolio import WeightSettings
from ..risk import RiskSettings, parse_factors
from .backtest import BacktestSettings, CostModel
from .protocol import Thresholds


@dataclass(frozen=True)
class ResearchSettings:
    validation_days: int = 120          # VALIDATION = [as_of-210d, as_of-90d)
    holdout_days: int = 90              # HOLDOUT = ostatnie 90 dni - sito F2 go nie ładuje (sekcja 19: 60 -> 90)
    rebalance_hours: int = 24
    fee: float = 0.0005
    slippage: float = 0.0002
    gross_leverage: float = 1.0
    max_weight: float = 0.10
    max_candidates_per_run: int = 500
    thresholds: Thresholds = Thresholds()
    # faktory neutralizowane w backteście sita i monitora; konta mają własne `neutralize` (te same domyślne)
    neutralize: Tuple[str, ...] = RiskSettings.factors

    @property
    def backtest(self) -> BacktestSettings:
        return BacktestSettings(rebalance_hours=self.rebalance_hours,
                                costs=CostModel(fee=self.fee, slippage=self.slippage),
                                weights=WeightSettings(gross_leverage=self.gross_leverage,
                                                       max_weight=self.max_weight),
                                risk=RiskSettings(factors=tuple(self.neutralize)))

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "ResearchSettings":
        env = os.environ if env is None else env
        d = cls()

        def num(name: str, default, kind):
            raw = env.get(name)
            return kind(raw) if raw not in (None, "") else default

        return cls(
            validation_days=num("QUANT_VALIDATION_DAYS", d.validation_days, int),
            holdout_days=num("QUANT_HOLDOUT_DAYS", d.holdout_days, int),
            rebalance_hours=num("QUANT_REBALANCE_HOURS", d.rebalance_hours, int),
            fee=num("QUANT_FEE", d.fee, float),
            slippage=num("QUANT_SLIPPAGE", d.slippage, float),
            max_candidates_per_run=num("QUANT_MAX_CANDIDATES_PER_RUN", d.max_candidates_per_run, int),
            # "market,size" | "none" (tylko neutralność dolarowa) | puste = domyślne
            neutralize=parse_factors(env.get("QUANT_NEUTRALIZE") or None),
        )
