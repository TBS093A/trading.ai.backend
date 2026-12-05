"""
Rebalans kont strategy='formula' (sekcje 10-11 projektu), codziennie 00:05 UTC.

Dla każdego konta (Template Method - kroki stałe, miejsce wykonania wymienne przez ExecutionVenue):
1. slot rebalansu (at = początek okresu rebalance_hours); przebieg już zakończony w tym slocie = pomijany,
   rozpoczęty (planned / executing) = wznawiany (client_order_id chroni przed podwójnym zleceniem);
2. panel do ostatniej zamkniętej świecy: uniwersum w chwili `at` + kontrakty trzymane;
3. funding za okres trzymania (prawdziwe rozliczenia od poprzedniego rebalansu) -> gotówka i pozycje;
4. score'y aktywnych wzorów w ostatniej świecy -> portfolio.build_targets (alpha z ICIR paper,
   neutralizacja faktorów z ustawienia konta `neutralize`, ekspozycje z risk.factor_exposures);
5. guardy; 'halt' = rebalans 'skipped' / 'failed' + zdarzenie + alert w outboxie;
6. plan_rebalance -> zlecenia (redukcje najpierw) -> venue -> rebalans done | partial | failed;
7. wycena pozycji, gotówka, snapshot kapitału (trading_equity), kill switch po max drawdown.

Przy kroku 4 konto jest porównywane z modelem za miniony okres (tracking.py): wynik wag docelowych
poprzedniego rebalansu vs faktyczna zmiana kapitału; trwały rozjazd = alert tracking.divergence.
"""

import logging
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np

from ..formula import compile_formula, evaluate
from ..market_data import settlement_rates
from ..portfolio import build_targets, daily_returns, formula_alphas
from ..risk import factor_exposures
from .domain import FINAL_STATUSES, FormulaAccountSettings, Position
from .guards import GuardContext, run_guards
from .plan import plan_rebalance
from .ports import AccountRepository, ActiveFormulas, AlphaSource, ExecutionRepository, ExecutionVenue, Outbox
from .tracking import TRACKED_STATUSES, divergence, period_tracking, tracking_summary

logger = logging.getLogger(__name__)

HOUR_MS = 3_600_000
ALERT_REASONS = ("stale_data", "daily_loss", "turnover_spike")


def account_cash(account: Dict[str, Any], positions: Dict[str, Position]) -> float:
    """Gotówka = kapitał startowy + zrealizowany PnL - opłaty + funding ze wszystkich pozycji (wiersze z qty 0
    zostają). Liczona z pozycji, nie przyrostowo - wznowienie przebiegu niczego nie liczy podwójnie."""
    return float(account["starting_equity"]) + sum(p.realized_pnl - p.fees + p.funding for p in positions.values())


class ExecutionService:
    def __init__(self, panels, formulas: ActiveFormulas, accounts: AccountRepository, repo: ExecutionRepository,
                 venue_factory: Callable[[Dict[str, Any], FormulaAccountSettings], ExecutionVenue],
                 alphas: Optional[AlphaSource] = None, outbox: Optional[Outbox] = None):
        self.panels = panels
        self.formulas = formulas
        self.accounts = accounts
        self.repo = repo
        self.venue_factory = venue_factory
        self.alphas = alphas
        self.outbox = outbox

    async def rebalance_all(self, now_ms: int) -> Dict[str, Any]:
        out = {}
        for account in await self.accounts.formula_accounts(enabled_only=True):
            try:
                out[account["id"]] = await self.rebalance(account, now_ms)
            except Exception as e:
                logger.error(f"Quant rebalance: konto {account['id']} nie powiodło się: {e}", exc_info=True)
                await self.accounts.log_event(account["id"], "rebalance_error", str(e), market_time=now_ms)
                await self._alert("rebalance.failed", {"account_id": account["id"], "reason": str(e)}, now_ms)
                out[account["id"]] = {"status": "failed", "reason": str(e)}
        return {"accounts": len(out), "results": out}

    # ─────────── jedno konto ───────────

    async def rebalance(self, account: Dict[str, Any], now_ms: int) -> Dict[str, Any]:
        settings = FormulaAccountSettings.from_dict(account.get("risk_json"))
        period = settings.portfolio.rebalance_hours * HOUR_MS
        at = now_ms - now_ms % period
        existing = await self.repo.rebalance_at(account["id"], at)
        if existing and existing["status"] in FINAL_STATUSES:
            return {"status": "already", "rebalance_id": existing["id"], "previous_status": existing["status"]}
        rebalance_id = existing["id"] if existing else await self.repo.create_rebalance(account["id"], at, now_ms)
        venue = self.venue_factory(account, settings)

        formulas = await self.formulas.list(list(settings.formula_statuses), 100, 0)
        # giełda wygrywa: pozycje z giełdy przed planowaniem (paper - nic do porównania)
        recon_before = await self._reconcile(venue, account, at, now_ms, "before")
        positions = await venue.positions(account["id"])
        panel, t = await self._panel(formulas, positions, at, settings)
        prices = self._prices(panel, t)

        # funding za okres od poprzedniego rebalansu (pozycje trzymane w tym czasie); wznowiony przebieg
        # już go naliczył. Na giełdzie funding nalicza giełda (jest w saldzie).
        previous = await self.repo.last_rebalance(account["id"], before=at)
        funding = {}
        if venue.simulates_funding and not existing:
            funding = self._funding(panel, positions, previous["at"] if previous else None, at)
        if funding:
            for sym, amount in funding.items():
                positions[sym].funding += amount
            await self.repo.save_positions(account["id"], [positions[s] for s in funding])
        cash = await venue.cash(account, positions)

        equity = cash + sum(p.unrealized(prices.get(p.symbol, p.avg_price)) for p in positions.values())
        current = np.array([positions[s].qty * prices[s] / equity if s in positions and s in prices and equity > 0
                            else 0.0 for s in panel.symbols])
        # konto vs model za okres od poprzedniego rebalansu (przed handlem w tym slocie)
        tracking = await self._tracking(account, previous, panel, t, at, equity) if not existing else None

        scored, scores = await self._scores(formulas, panel, t, account["id"], now_ms)
        icirs = await self.alphas.icirs([f.id for f in scored]) if (self.alphas and scored) else {}
        alphas = formula_alphas([icirs.get(f.id) for f in scored])
        returns = daily_returns(panel.fields["close"], panel.times, t, settings.portfolio.vol_lookback_days)
        exposures = factor_exposures(panel, t, settings.portfolio.risk) if settings.portfolio.neutralize else None
        targets = build_targets(scores, alphas, returns, current, settings.portfolio, exposures) if scored else \
            {"weights": np.zeros(len(panel.symbols)), "scale": 1.0, "vol_before": None, "turnover": 0.0,
             "turnover_wanted": 0.0, "factor_exposure": {}}
        # margin: suma |w| <= dźwignia * bufor (na giełdzie margin isolated per symbol; paper tak samo)
        margin_cap = settings.execution.leverage * settings.execution.margin_buffer
        gross = float(np.abs(targets["weights"]).sum())
        if gross > margin_cap:
            targets["weights"] = targets["weights"] * (margin_cap / gross)
            targets["margin_scaled"] = margin_cap / gross
        weights = {s: float(w) for s, w in zip(panel.symbols, targets["weights"]) if abs(w) > 1e-9}
        formulas_info = [{"id": f.id, "hash": f.formula_hash, "status": f.status, "alpha": float(a),
                          "icir": icirs.get(f.id)} for f, a in zip(scored, alphas)]
        meta = {"scale": targets["scale"], "vol_before": targets["vol_before"], "turnover": targets["turnover"],
                "turnover_wanted": targets["turnover_wanted"], "equity": equity, "bar_time": int(panel.times[t]),
                "margin_scaled": targets.get("margin_scaled"),
                # ekspozycja wag na faktory (z-score ekspozycji); ~0 = neutralizacja zadziałała
                "factor_exposure": targets.get("factor_exposure") or {}}
        if existing:
            # wznowiony przebieg: kapitał już po części zleceń, tracking zostaje z pierwszej próby
            tracking = ((await self.repo.target_at(account["id"], at)) or {}).get("meta_json", {}).get("tracking")
        meta["tracking"] = tracking
        await self.repo.save_target(account["id"], at, weights, formulas_info, meta)
        if tracking is not None:
            await self._check_tracking(account, at, tracking["diff"], settings, now_ms)

        universe_now = panel.universe[t]
        coverage = float((~np.isnan(panel.fields["close"][t]) & universe_now).sum() / universe_now.sum()) \
            if universe_now.sum() else 0.0
        ctx = GuardContext(account=account, settings=settings.execution,
                           max_turnover=settings.portfolio.max_turnover, now=now_ms,
                           latest_bar_time=int(panel.times[t]) if not np.isnan(panel.fields["close"][t]).all()
                           else None, coverage=coverage, equity=equity,
                           equity_day_ago=await self.accounts.equity_before(account["id"], at - HOUR_MS),
                           turnover_wanted=targets["turnover_wanted"], initial=not np.abs(current).sum() > 0)
        results = run_guards(ctx)
        for r in results:
            await self.accounts.log_event(account["id"], f"guard_{r.reason}", f"guard {r.action}: {r.reason}",
                                          data=r.detail, market_time=at)
            if r.reason in ALERT_REASONS:
                await self._alert(r.reason, {"account_id": account["id"], "rebalance_id": rebalance_id,
                                             "action": r.action, **r.detail}, now_ms)
        halt = next((r for r in results if r.action == "halt"), None)

        status, reason, fills, plan = "done", None, [], None
        if halt is not None:
            status, reason = ("skipped" if halt.reason == "kill_switch" else "failed"), halt.reason
        elif not scored:
            status, reason = "skipped", "no_active_formulas"
        if halt is None:
            # brak aktywnych wzorów = zamknięcie pozycji (wagi docelowe 0)
            rules = await venue.rules(sorted(set(weights) | set(positions)))
            plan = plan_rebalance(account["id"], rebalance_id, equity, weights,
                                  {s: p.qty for s, p in positions.items()}, prices, rules,
                                  settings.portfolio.min_trade_notional)
            await self.repo.update_rebalance(rebalance_id, "executing", plan=plan.as_dict())
            errors = []
            for order in plan.orders:
                try:
                    fills.append(await venue.place_market(account["id"], rebalance_id, order, now_ms))
                except Exception as e:
                    errors.append({"symbol": order.symbol, "client_order_id": order.client_order_id,
                                   "error": str(e)})
            if errors:
                status = "partial" if fills else "failed"
                reason = f"{len(errors)} order(s) failed"
                await self._alert("rebalance.failed", {"account_id": account["id"], "rebalance_id": rebalance_id,
                                                       "status": status, "errors": errors[:10]}, now_ms)

        for d in getattr(venue, "deviations", []):
            await self.accounts.log_event(account["id"], "fill_deviation",
                                          f"{d['symbol']}: wypełnienie {d['fill']} vs odniesienie {d['price_ref']} "
                                          f"({d['deviation_pct']}%)", data=d, market_time=at)

        # po wykonaniu: rekoncyliacja (rozbieżność tutaj = wykonanie inne niż zapisane -> alert), wycena, kapitał
        recon_after = await self._reconcile(venue, account, at, now_ms, "after") if fills else []
        positions = await venue.positions(account["id"])
        cash = await venue.cash(account, positions)
        for p in positions.values():
            if p.symbol in prices:
                p.mark_price, p.mark_time = prices[p.symbol], int(panel.times[t])
        await self.repo.save_positions(account["id"], list(positions.values()))
        equity = cash + sum(p.unrealized() for p in positions.values())
        open_positions = sum(1 for p in positions.values() if abs(p.qty) > 1e-12)
        peak = max(float(account.get("peak_equity") or equity), equity)
        await self.accounts.update(account["id"], cash=cash, peak_equity=peak)
        await self.accounts.snapshot_equity(account["id"], at, equity, cash, open_positions)
        if peak > 0 and (peak - equity) / peak * 100 >= settings.execution.max_drawdown_stop_pct \
                and not account.get("kill_switch"):
            msg = f"max drawdown {settings.execution.max_drawdown_stop_pct}% od szczytu {peak:.2f}"
            await self.accounts.update(account["id"], kill_switch=True, kill_reason=msg)
            await self.accounts.log_event(account["id"], "kill_switch", msg, market_time=at)
            await self._alert("kill_switch", {"account_id": account["id"], "reason": msg}, now_ms)

        summary = {"orders": len(plan.orders) if plan else 0, "fills": len(fills),
                   "skipped_orders": len(plan.skipped) if plan else 0, "funding": sum(funding.values()),
                   "fees": sum(f.fee for f in fills), "equity": equity, "cash": cash,
                   "open_positions": open_positions, "formulas": len(scored),
                   "reconcile_before": len(recon_before), "reconcile_after": len(recon_after), **meta}
        await self.repo.update_rebalance(rebalance_id, status, reason=reason, summary=summary, finished_at=now_ms)
        await self.accounts.log_event(account["id"], "rebalance",
                                      f"rebalans {status}: {len(fills)} wypełnień, kapitał {equity:.2f}",
                                      data={"rebalance_id": rebalance_id, "reason": reason}, market_time=at)
        return {"status": status, "reason": reason, "rebalance_id": rebalance_id, **summary}

    # ─────────── kroki ───────────

    async def _reconcile(self, venue, account: Dict[str, Any], at: int, now_ms: int, when: str) -> List[Dict]:
        """Rozbieżności giełda vs baza (już poprawione w bazie) -> zdarzenia; po wykonaniu także alert."""
        differences = (await venue.reconcile(account["id"])).get("differences") or []
        for d in differences:
            await self.accounts.log_event(account["id"], "reconcile",
                                          f"{when}: {d['symbol']} giełda {d['exchange']:+.8g} ≠ baza {d['db']:+.8g} "
                                          f"- przyjęta giełda", data={**d, "when": when}, market_time=at)
        if differences and when == "after":
            await self._alert("reconcile.mismatch", {"account_id": account["id"], "when": when,
                                                     "differences": differences[:10]}, now_ms)
        return differences

    async def _panel(self, formulas: Sequence[Any], positions: Dict[str, Position], at: int,
                     settings: FormulaAccountSettings):
        warmup = 0
        for f in formulas:
            try:
                warmup = max(warmup, compile_formula(f.formula).complexity.warmup)
            except Exception:
                pass
        end = at - HOUR_MS
        start = end - (warmup + 24 * (settings.portfolio.vol_lookback_days + 2)) * HOUR_MS
        members = await self.panels.universe_at(at)
        held = {s for s, p in positions.items() if abs(p.qty) > 1e-12}
        symbols = sorted({m["symbol"] for m in members} | held)
        panel = await self.panels.panel(start, end, symbols)
        # ostatnia świeca z jakąkolwiek ceną (świeżość ocenia StaleDataGuard)
        has_close = ~np.isnan(panel.fields["close"]).all(axis=1)
        rows = np.flatnonzero(has_close)
        t = int(rows[-1]) if len(rows) else len(panel.times) - 1
        # uniwersum dla score'ów: członkowie w chwili `at` (snapshot), nie trzymane spoza niego
        member_set = {m["symbol"] for m in members}
        if member_set:
            panel.universe[t] = np.array([s in member_set for s in panel.symbols])
        return panel, t

    async def _tracking(self, account: Dict[str, Any], previous: Optional[Dict[str, Any]], panel, t: int, at: int,
                        equity_before: float) -> Optional[Dict[str, Any]]:
        """Model (wagi docelowe z poprzedniego rebalansu) vs realizacja konta za okres previous -> at."""
        if previous is None or previous.get("status") not in TRACKED_STATUSES:
            return None
        target = await self.repo.target_at(account["id"], previous["at"])
        if not target:
            return None
        equity_after = await self.accounts.equity_before(account["id"], previous["at"])
        return period_tracking(target.get("weights_json") or {}, panel,
                               (target.get("meta_json") or {}).get("bar_time"), t, previous["at"], at,
                               equity_after, equity_before)

    async def _check_tracking(self, account: Dict[str, Any], at: int, diff: float,
                              settings: FormulaAccountSettings, now_ms: int) -> None:
        s = settings.execution.tracking
        history = await self.repo.rebalances(account["id"], s.window, 0)
        diffs = [((r.get("summary_json") or {}).get("tracking") or {}).get("diff")
                 for r in sorted(history, key=lambda r: r["at"]) if r["at"] < at] + [diff]
        alert = divergence(diffs, s)
        if alert:
            await self.accounts.log_event(account["id"], "tracking_divergence",
                                          f"konto vs model: średnio {alert['mean_abs_diff_pct']}% na okres "
                                          f"(próg {alert['threshold_pct']}%)", data=alert, market_time=at)
            await self._alert("tracking.divergence", {"account_id": account["id"], "at": at, **alert}, now_ms)

    @staticmethod
    def _prices(panel, t: int) -> Dict[str, float]:
        close = panel.fields["close"]
        out = {}
        for j, s in enumerate(panel.symbols):
            col = close[:t + 1, j]
            valid = np.flatnonzero(~np.isnan(col))
            if len(valid):
                out[s] = float(col[valid[-1]])
        return out

    @staticmethod
    def _funding(panel, positions: Dict[str, Position], since: Optional[int], until: int) -> Dict[str, float]:
        """Funding pozycji trzymanych od `since` do `until`: long płaci dodatnią stawkę, short ją dostaje.
        Rozliczenia = prawdziwe zdarzenia fundingu z danych (8 h / 4 h / 1 h zależnie od kontraktu, jak
        w backteście)."""
        if since is None:
            return {}
        close_times = panel.times + HOUR_MS
        settled = settlement_rates(panel)
        rows = np.flatnonzero((close_times > since) & (close_times <= until))
        out = {}
        col = {s: j for j, s in enumerate(panel.symbols)}
        for sym, p in positions.items():
            j = col.get(sym)
            if j is None or abs(p.qty) <= 1e-12 or not len(rows):
                continue
            # cena przy rozliczeniu = close świecy rozliczenia; brak świecy = ostatnie znane close (jak backtest
            # i tracking), bez żadnego - cena średnia pozycji
            rates = settled[rows, j]
            closes = panel.fields["close"][:rows[-1] + 1, j]
            known = np.where(~np.isnan(closes), np.arange(len(closes)), -1)
            last = np.maximum.accumulate(known)[rows]
            marks = np.where(last >= 0, closes[np.maximum(last, 0)], p.avg_price)
            amount = float(-(p.qty * marks * rates).sum())
            if amount:
                out[sym] = amount
        return out

    async def _scores(self, formulas: Sequence[Any], panel, t: int, account_id: int, now_ms: int):
        scored, scores = [], []
        universe = panel.universe[t]
        for f in formulas:
            try:
                s = evaluate(compile_formula(f.formula).node, panel)[t]
            except Exception as e:
                await self.accounts.log_event(account_id, "formula_error", f"wzór {f.id}: {e}", market_time=now_ms)
                continue
            s = np.where(universe, s, np.nan)
            if (~np.isnan(s)).sum():
                scored.append(f)
                scores.append(s)
        return scored, scores

    async def _alert(self, topic: str, payload: Dict[str, Any], now_ms: int) -> None:
        if self.outbox is not None:
            await self.outbox.publish(topic, payload, now_ms)

    # ─────────── odczyt dla API ───────────

    async def account_view(self, account_id: int) -> Optional[Dict[str, Any]]:
        account = await self.accounts.get(account_id)
        if account is None or account.get("strategy") != "formula":
            return None
        positions = await self.repo.positions(account_id)
        unrealized = sum(p.unrealized() for p in positions.values())
        # paper: gotówka z pozycji; giełda: saldo z ostatniego rebalansu (giełdy nie pytamy przy odczycie)
        cash = account_cash(account, positions) if account.get("exchange") == "paper" else float(account["cash"])
        return {"account": account, "equity": cash + unrealized, "unrealized": unrealized,
                "positions": [p.__dict__ for p in positions.values() if abs(p.qty) > 1e-12],
                "target": await self.repo.latest_target(account_id),
                "settings": FormulaAccountSettings.from_dict(account.get("risk_json")).as_dict()}

    async def history(self, account_id: int, limit: int, offset: int) -> List[Dict[str, Any]]:
        return await self.repo.rebalances(account_id, limit, offset)

    async def tracking(self, account_id: int, limit: int) -> Dict[str, Any]:
        """Seria konto vs model z ostatnich `limit` rebalansów (od najstarszego) i podsumowanie."""
        rows = sorted(await self.repo.rebalances(account_id, limit, 0), key=lambda r: r["at"])
        series = [{"at": r["at"], **{k: tr[k] for k in ("prev_at", "model", "model_price", "model_funding",
                                                         "realized", "diff")}}
                  for r in rows if (tr := (r.get("summary_json") or {}).get("tracking"))]
        return {"series": series, "summary": tracking_summary(series)}
