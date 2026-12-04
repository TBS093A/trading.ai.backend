"""monitor - realne IC aktywnych wzorów, reguły emerytury, raport real vs backtest, alerty (faza F4)."""

from .alerts import AlertDispatcher, recipients_from_env, render
from .rules import (MonitorSettings, correlation_victims, drawdown_rule, ic_rule, max_drawdown, realized_icir,
                    t_stat)
from .service import MonitorService

__all__ = ["AlertDispatcher", "MonitorService", "MonitorSettings", "correlation_victims", "drawdown_rule",
           "ic_rule", "max_drawdown", "realized_icir", "recipients_from_env", "render", "t_stat"]
