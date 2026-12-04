"""
Kontekst promptu (Builder, sekcja 20.5). Deterministyczny: ten sam stan = ten sam tekst = ten sam context_hash.

W prompcie: spec DSL-a (z rejestru operatorów), aktywne wzory z metrykami DEV, ostatnie próby LLM-a z powodem
odrzucenia, skrót reżimu rynku (liczby). Bez nazw symboli, dat i liczb z VALIDATION / HOLDOUT.
"""

import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from ..formula import dsl_spec
from .domain import FAMILIES, GenerationContext

SYSTEM = (
    "You design quantitative trading formulas for a cross-sectional, market-neutral portfolio of crypto "
    "perpetual futures, rebalanced once a day. A formula is an expression in a small DSL; its value per asset "
    "is a score, and the portfolio goes long high scores and short low scores. Every candidate is backtested "
    "and filtered by strict statistical gates, and most candidates fail, so prefer simple formulas with a clear "
    "economic rationale over complex curve-fitted ones. Use only the variables, operators and windows from the "
    "DSL specification. Answer with the JSON object described by the response schema."
)

PERIODS_PER_YEAR = 365


def _sharpe_from_sr(sr_period: Optional[float]) -> Optional[float]:
    return None if sr_period is None else round(sr_period * math.sqrt(PERIODS_PER_YEAR), 2)


def _num(value: Any, digits: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def market_summary(panel: Any, days: int = 30) -> Dict[str, Optional[float]]:
    """Skrót reżimu z ostatnich `days` dni panelu - same liczby, bez nazw i dat."""
    hours = days * 24
    close = np.asarray(panel.fields["close"])[-hours:]
    universe = np.asarray(panel.universe, dtype=bool)[-hours:]
    if len(close) < 48:
        return {}
    hourly = close[1:] / close[:-1] - 1
    vols = [np.nanstd(hourly[:, j]) * math.sqrt(24 * 365) for j in range(hourly.shape[1])
            if universe[-1, j] and np.isfinite(hourly[:, j]).sum() > 24]
    daily = close[23::24]
    daily_ret = daily[1:] / daily[:-1] - 1
    cols = [j for j in range(daily_ret.shape[1]) if universe[-1, j] and np.isfinite(daily_ret[:, j]).all()]
    corr = None
    if len(cols) >= 3 and len(daily_ret) >= 5:
        c = np.corrcoef(daily_ret[:, cols].T)
        corr = float(c[np.triu_indices(len(cols), 1)].mean())
    symbols = list(panel.symbols)
    market = None
    if "BTCUSDT" in symbols:
        m = close[:, symbols.index("BTCUSDT")]
        ok = m[np.isfinite(m)]
        market = float(ok[-1] / ok[0] - 1) if len(ok) > 1 else None
    funding = np.asarray(panel.fields["funding"])[-72:]
    funding_mean = float(np.nanmean(np.where(universe[-72:], funding, np.nan))) if np.isfinite(funding).any() else None
    return {"median_annual_volatility": float(np.median(vols)) if vols else None,
            "mean_pairwise_daily_correlation": corr, "market_asset_return": market,
            "mean_funding_rate_3d": funding_mean}


class PromptContextBuilder:
    def __init__(self, n_proposals: int):
        self.n = n_proposals
        self.sections: List[str] = []
        self.known: List[str] = []
        self.families: List[str] = []
        self.stats: Dict[str, Any] = {}

    def dsl(self, spec: Optional[Dict[str, Any]] = None) -> "PromptContextBuilder":
        spec = spec or dsl_spec()
        lines = ["## DSL specification", "Variables:"]
        lines += [f"- {v['name']}: {v['doc']}" for v in spec["variables"]]
        lines.append("Operators:")
        for o in spec["operators"]:
            if o.get("infix"):
                usage = f"{o['infix']}x" if len(o["args"]) == 1 else f"x {o['infix']} y"
            else:
                usage = f"{o['name']}({', '.join(o['args'])})"
            lines.append(f"- {usage} [{o['kind']}]: {o['doc']}")
        lines.append(f"Allowed windows (candles of 1h): {', '.join(str(w) for w in spec['windows'])}")
        lines.append(f"Allowed exponents: {', '.join(str(e) for e in spec['exponents'])}")
        limits = spec["limits"]
        lines.append(f"Limits: at most {limits['max_nodes']} nodes, depth {limits['max_depth']}, "
                     f"{limits['max_constants']} numeric constants.")
        lines += ["Semantics:"] + [f"- {s}" for s in spec["semantics"]]
        self.sections.append("\n".join(lines))
        return self

    def active(self, formulas: Sequence[Any]) -> "PromptContextBuilder":
        lines = ["## Active formulas (in the portfolio)"]
        if not formulas:
            lines.append("None yet.")
        for f in sorted(formulas, key=lambda f: f.id):
            dev = (f.metrics or {}).get("dev") or {}
            lines.append(f"- hash {f.formula_hash} | family {f.family or 'n/a'} | {f.formula} | DEV sharpe "
                         f"{_num(dev.get('sharpe_net'), 2)}, rank IC {_num(dev.get('rank_ic_mean'))}")
            self.known.append(f.formula_hash)
            if f.family:
                self.families.append(f.family)
        self.stats["active"] = len(formulas)
        self.sections.append("\n".join(lines))
        return self

    def recent_trials(self, trials: Sequence[Dict[str, Any]]) -> "PromptContextBuilder":
        """Ostatnie próby LLM-a. Odrzucenie na VALIDATION bez liczb (LLM widzi tylko pass / fail)."""
        lines = ["## Your recent candidates and what happened to them"]
        if not trials:
            lines.append("None yet.")
        for t in sorted(trials, key=lambda t: t["id"]):
            if t["stage"] == "validation" and t["outcome"] != "validated":
                result = "rejected: failed the out-of-sample validation period"
            elif t["outcome"] == "validated":
                result = "passed all gates"
            else:
                result = f"rejected at {t['stage']}: {t.get('reject_reason') or ''}".strip()
            sharpe = _sharpe_from_sr(t.get("sr_period"))
            hash_part = f"hash {t['formula_hash']} | " if t.get("formula_hash") else ""
            lines.append(f"- {hash_part}{t['formula']} | DEV sharpe {_num(sharpe, 2)} | {result}")
            if t.get("formula_hash") and t["stage"] not in ("parse", "dedupe"):
                self.known.append(t["formula_hash"])
        self.stats["recent_trials"] = len(trials)
        self.sections.append("\n".join(lines))
        return self

    def market(self, summary: Dict[str, Optional[float]]) -> "PromptContextBuilder":
        lines = ["## Market regime (last 30 days, numbers only)"]
        labels = {"median_annual_volatility": "median annualized volatility of the assets",
                  "mean_pairwise_daily_correlation": "mean pairwise correlation of daily returns",
                  "market_asset_return": "return of the market asset (largest coin)",
                  "mean_funding_rate_3d": "mean funding rate per settlement, last 3 days"}
        for key, label in labels.items():
            if key in summary:
                lines.append(f"- {label}: {_num(summary[key], 4)}")
        self.sections.append("\n".join(lines))
        return self

    def task(self) -> "PromptContextBuilder":
        missing = [f for f in FAMILIES if f not in self.families and f != "mixed"]
        mutations = self.n // 2 if self.known else 0
        lines = ["## Task",
                 f"Propose exactly {self.n} new formulas.",
                 f"- {mutations} of them: improvements or variations of the most promising formulas above; set "
                 "parent_hash to the hash of the formula you start from." if mutations else
                 "- There is no history yet: all proposals are new ideas; set parent_hash to null.",
                 f"- The rest: new ideas, preferably from families missing in the portfolio: "
                 f"{', '.join(missing) or 'any'}; parent_hash null.",
                 "- Do not repeat formulas listed above. For each formula give a 1-3 sentence hypothesis."]
        self.sections.append("\n".join(lines))
        return self

    def build(self) -> GenerationContext:
        prompt = "\n\n".join(self.sections)
        digest = hashlib.sha256(json.dumps([SYSTEM, prompt]).encode()).hexdigest()
        return GenerationContext(system=SYSTEM, prompt=prompt, context_hash=digest,
                                 known_hashes=tuple(dict.fromkeys(self.known)), stats=dict(self.stats))
