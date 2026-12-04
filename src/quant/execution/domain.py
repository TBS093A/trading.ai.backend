"""
Model domenowy wykonania (sekcja 11 projektu): pozycje netto per kontrakt, zlecenia rebalansu, wypełnienia.

Pozycja netto: qty ze znakiem (+ long, - short), średnia cena wejścia; jeden wiersz na (konto, kontrakt).
Zlecenia są rynkowe (market); część zmniejszająca pozycję idzie jako reduce_only i zawsze przed częścią
zwiększającą (zwolnienie margin przed jego użyciem).
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..portfolio import PortfolioSettings
from .tracking import TrackingSettings

REBALANCE_STATUSES = ("planned", "executing", "done", "partial", "failed", "skipped")
FINAL_STATUSES = ("done", "partial", "failed", "skipped")


@dataclass
class Position:
    symbol: str
    qty: float = 0.0                 # + long, - short
    avg_price: float = 0.0
    realized_pnl: float = 0.0
    fees: float = 0.0
    funding: float = 0.0
    mark_price: Optional[float] = None
    mark_time: Optional[int] = None

    def unrealized(self, price: Optional[float] = None) -> float:
        price = self.mark_price if price is None else price
        if price is None or not self.qty:
            return 0.0
        return self.qty * (price - self.avg_price)


@dataclass(frozen=True)
class SymbolRules:
    step_size: float = 0.0           # 0 = bez zaokrąglania (paper)
    min_qty: float = 0.0
    min_notional: float = 0.0


@dataclass(frozen=True)
class Order:
    symbol: str
    side: str                        # buy | sell
    qty: float                       # > 0
    reduce_only: bool
    client_order_id: str
    price_ref: float                 # cena odniesienia (paper: wypełnienie, live: kontrola poślizgu)

    @property
    def signed_qty(self) -> float:
        return self.qty if self.side == "buy" else -self.qty


@dataclass
class RebalancePlan:
    orders: List[Order] = field(default_factory=list)
    skipped: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {"orders": [o.__dict__ for o in self.orders], "skipped": self.skipped}


@dataclass(frozen=True)
class Fill:
    client_order_id: str
    symbol: str
    side: str
    qty: float
    price: float
    fee: float
    at: int
    reduce_only: bool = False
    realized_pnl: float = 0.0


@dataclass(frozen=True)
class ExecutionSettings:
    """Koszty paper i progi guardów. Wartości procentowe jak w RiskSettings kont setupów."""
    fee_pct: float = 0.04
    slippage_pct: float = 0.02
    stale_hours: float = 2.0             # ostatnia zamknięta świeca starsza -> stale_data
    min_coverage: float = 0.8            # kontrakty uniwersum z ceną w ostatniej świecy
    turnover_spike: float = 2.0          # chciany obrót > spike * max_turnover -> alert, wykonanie przycięte
    daily_loss_limit_pct: float = 2.0
    max_drawdown_stop_pct: float = 15.0  # od szczytu kapitału -> kill switch konta
    # giełda (testnet / live)
    leverage: int = 2                    # dźwignia na symbol, margin isolated
    margin_buffer: float = 0.95          # wartość brutto portfela <= saldo * dźwignia * bufor
    max_fill_deviation_pct: float = 2.0  # wypełnienie dalej od ceny odniesienia -> zdarzenie fill_deviation
    # konto vs model (tracking.py)
    tracking_window: int = 7             # ostatnie okresy do średniego rozjazdu
    tracking_alert_pct: float = 0.5      # średni |realizacja - model| w % na okres -> alert tracking.divergence

    @property
    def tracking(self) -> TrackingSettings:
        return TrackingSettings(window=self.tracking_window, alert_pct=self.tracking_alert_pct)

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "ExecutionSettings":
        return cls(**{k: v for k, v in (data or {}).items() if k in cls.__dataclass_fields__})

    def as_dict(self) -> Dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


@dataclass(frozen=True)
class FormulaAccountSettings:
    """risk_json konta strategy='formula': ustawienia portfela + wykonania + które statusy wzorów handluje."""
    portfolio: PortfolioSettings = PortfolioSettings()
    execution: ExecutionSettings = ExecutionSettings()
    formula_statuses: Tuple[str, ...] = ("paper", "live")

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "FormulaAccountSettings":
        data = data or {}
        statuses = tuple(data.get("formula_statuses") or cls.formula_statuses)
        return cls(PortfolioSettings.from_dict(data), ExecutionSettings.from_dict(data), statuses)

    def as_dict(self) -> Dict:
        return {**self.portfolio.as_dict(), **self.execution.as_dict(),
                "formula_statuses": list(self.formula_statuses)}


def apply_fill(position: Position, signed_qty: float, price: float, fee: float) -> Tuple[Position, float]:
    """Nowa pozycja po wypełnieniu i zrealizowany PnL (bez opłaty). Średnia cena rośnie tylko przy
    powiększaniu; przejście przez zero otwiera resztę po cenie wypełnienia."""
    q0, avg = position.qty, position.avg_price
    q1 = q0 + signed_qty
    realized = 0.0
    if q0 == 0 or (q0 > 0) == (signed_qty > 0):
        new_avg = (abs(q0) * avg + abs(signed_qty) * price) / abs(q1) if q1 else 0.0
    else:
        closed = min(abs(signed_qty), abs(q0))
        realized = closed * (price - avg) * (1 if q0 > 0 else -1)
        if abs(q1) < 1e-12:
            q1, new_avg = 0.0, 0.0
        elif (q1 > 0) == (q0 > 0):
            new_avg = avg
        else:
            new_avg = price
    return Position(position.symbol, q1, new_avg, position.realized_pnl + realized, position.fees + fee,
                    position.funding, position.mark_price, position.mark_time), realized
