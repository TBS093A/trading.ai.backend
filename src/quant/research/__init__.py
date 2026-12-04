"""
research - backtest przekrojowy, metryki, protokół okien (DEV / VALIDATION / HOLDOUT), deflated Sharpe,
sito kandydatów z księgą prób, baseline'y. Publiczne API modułu (fasada).

Rdzeń (backtest, metrics, stats, protocol, sieve, baselines) to czyste funkcje na numpy; I/O tylko w serwisie.
"""

from .backtest import ENGINE_VERSION, BacktestResult, BacktestSettings, CostModel, market_regimes, run_backtest
from .baselines import HAND_WRITTEN, hand_written, random_candidates
from .metrics import breakdown, core_metrics, with_deflated_sharpe
from .protocol import Period, Periods, Thresholds, walk_forward
from .service import GENERATORS, NoData, ResearchService, equity_curve
from .settings import ResearchSettings
from .sieve import Candidate, Sieve, SieveContext, Verdict, default_stages
from .stats import deflated_sharpe, newey_west_t

__all__ = [
    "ENGINE_VERSION", "BacktestResult", "BacktestSettings", "CostModel", "market_regimes", "run_backtest",
    "HAND_WRITTEN", "hand_written", "random_candidates", "breakdown", "core_metrics", "with_deflated_sharpe",
    "Period", "Periods", "Thresholds", "walk_forward", "GENERATORS", "NoData", "ResearchService",
    "equity_curve", "ResearchSettings", "Candidate", "Sieve", "SieveContext", "Verdict", "default_stages",
    "deflated_sharpe", "newey_west_t",
]
