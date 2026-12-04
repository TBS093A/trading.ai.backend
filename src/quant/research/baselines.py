"""
Baseline'y (sekcja 7 projektu): klasyczne wzory ręczne i generator losowy z tej samej gramatyki.

Pytanie kontrolne całego systemu: czy wzory LLM-a przechodzą sito częściej niż losowe? Bez tych dwóch grup
porównawczych nie da się tego stwierdzić.
"""

import random
from typing import List, Optional, Tuple

from ..formula import random_formula, render

# (hipoteza, wzór) - wyższy score = long
HAND_WRITTEN: Tuple[Tuple[str, str], ...] = (
    ("momentum 7d", "rank(ts_sum(returns, 168))"),
    ("momentum 30d", "rank(ts_sum(returns, 720))"),
    ("reversal 24h", "-rank(ts_sum(returns, 24))"),
    ("reversal 1h", "-rank(returns)"),
    ("low volatility 7d", "-rank(ts_std(returns, 168))"),
    ("risk-adjusted momentum 7d", "rank(ts_mean(returns, 168) / ts_std(returns, 168))"),
    ("funding carry: short crowded longs", "-rank(ts_mean(funding, 72))"),
    ("reversal on volume shock", "-rank(ts_sum(returns, 24)) * rank(quote_volume / ts_mean(quote_volume, 168))"),
    ("taker buy pressure 24h", "rank(ts_mean(taker_buy_ratio, 24))"),
    ("taker buy exhaustion 72h", "-rank(ts_mean(taker_buy_ratio, 72))"),
    ("low beta to BTC", "-rank(ts_corr(returns, btc_returns, 720) * ts_std(returns, 720))"),
    ("near 30d high", "rank(close / ts_max(high, 720))"),
    ("distance from 7d EMA", "rank(close / ema(close, 168) - 1)"),
    ("relative strength vs BTC 7d", "rank(ts_sum(returns - btc_returns, 168))"),
    ("negative skew premium 30d", "-rank(ts_skew(returns, 720))"),
    # residual momentum (Blitz, Huij & Martens 2011): momentum z ruchu własnego aktywa, bez bety do BTC
    ("residual momentum 30d", "rank(ts_sum(resid_returns, 720) / ts_std(resid_returns, 720))"),
    ("residual reversal 24h", "-rank(ts_sum(resid_returns, 24))"),
)


def hand_written() -> List[Tuple[str, str]]:
    return list(HAND_WRITTEN)


def random_candidates(n: int, seed: Optional[int] = None, max_depth: int = 4) -> List[Tuple[str, str]]:
    """n losowych wzorów (deterministycznie dla danego seeda)."""
    rng = random.Random(seed)
    return [("random", render(random_formula(rng, max_depth=max_depth))) for _ in range(n)]
