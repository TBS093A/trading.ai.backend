"""
Alerty e-mail z quant_outbox (Observer przez transactional outbox, sekcja 12 projektu).

Zdarzenia: formula.promoted, formula.retired, formula.retire_suggested (live), rebalance.failed,
stale_data, daily_loss, turnover_spike, kill_switch, tracking.divergence, reconcile.mismatch. Jeden mail zbiorczy (tekst + HTML z szablonu
src/templates/email/quant_alerts.html, motyw jak alerty setupów) na przebieg do adresów z
QUANT_ALERT_EMAILS (po przecinku), wysyłka przez SMTP_* (jak alerty setupów). Bez SMTP albo adresów
zdarzenia czekają w outboxie (nic nie jest oznaczane jako opublikowane), jak w src/harmonic_alerts.py.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

SUBJECTS = {
    "formula.promoted": "formula promoted",
    "formula.retired": "formula retired",
    "formula.retire_suggested": "LIVE formula should be retired",
    "rebalance.failed": "rebalance failed",
    "stale_data": "stale market data - rebalance halted",
    "daily_loss": "daily loss limit - rebalance halted",
    "turnover_spike": "turnover spike",
    "kill_switch": "kill switch",
    "tracking.divergence": "account diverges from model",
    "reconcile.mismatch": "exchange / database mismatch after rebalance",
}


def recipients_from_env() -> List[str]:
    return [a.strip() for a in os.getenv("QUANT_ALERT_EMAILS", "").split(",") if a.strip()]


def describe(event: Dict[str, Any]) -> str:
    p = event.get("payload_json") or {}
    at = _at(event["at"])
    topic = event["topic"]
    if topic.startswith("formula."):
        head = f"#{p.get('formula_id')} {p.get('from_status', '')} -> {p.get('to_status', '')}".strip()
        return f"[{at}] {SUBJECTS.get(topic, topic)}: {head}\n  {p.get('formula')}\n  reason: {p.get('reason')}"
    details = ", ".join(f"{k}={v}" for k, v in p.items() if k != "account_id")
    return f"[{at}] {SUBJECTS.get(topic, topic)} (account {p.get('account_id')}): {details}"


TOPIC_TONE = {   # topic -> klucz koloru z motywu maili (harmonic_alerts.THEME)
    "formula.promoted": "green", "formula.retired": "orange", "formula.retire_suggested": "yellow",
    "rebalance.failed": "red", "stale_data": "red", "daily_loss": "red", "turnover_spike": "yellow",
    "kill_switch": "red", "tracking.divergence": "yellow", "reconcile.mismatch": "red",
}


def _at(ms: int) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def event_view(event: Dict[str, Any], theme: Dict[str, str]) -> Dict[str, Any]:
    """Karta zdarzenia do szablonu HTML (quant_alerts.html)."""
    p = event.get("payload_json") or {}
    topic = event["topic"]
    view = {"label": SUBJECTS.get(topic, topic), "color": theme.get(TOPIC_TONE.get(topic, ""), theme["secondary"]),
            "time_utc": _at(event["at"]), "formula": None, "rows": []}
    if topic.startswith("formula."):
        move = f"{p.get('from_status')} → {p.get('to_status')}" if p.get("from_status") else ""
        view["title"] = f"Wzór #{p.get('formula_id')} {move}".strip()
        view["formula"] = p.get("formula")
        if p.get("reason"):
            view["rows"].append({"label": "powód", "value": p["reason"]})
    else:
        view["title"] = f"Konto #{p.get('account_id')}"
        view["rows"] = [{"label": k.replace("_", " "), "value": v} for k, v in p.items() if k != "account_id"]
    return view


def render_html(events: Sequence[Dict[str, Any]], subject: str, app_url: Optional[str] = None) -> str:
    from ...harmonic_alerts import FONTS, THEME, _templates   # wspólny motyw i loader szablonów maili
    views = [event_view(e, THEME) for e in events]
    counts: Dict[str, int] = {}
    for e in events:
        counts[e["topic"]] = counts.get(e["topic"], 0) + 1
    summary = [{"label": SUBJECTS.get(t, t), "count": n, "color": THEME.get(TOPIC_TONE.get(t, ""), THEME["secondary"])}
               for t, n in sorted(counts.items())]
    headline = f"{views[0]['label']}: {views[0]['title']}" if len(views) == 1 else f"{len(views)} zdarzeń silnika wzorów"
    return _templates().get_template("quant_alerts.html").render(
        subject=subject, headline=headline, preheader=" · ".join(f"{s['label']} {s['count']}" for s in summary),
        summary=summary, events=views, app_url=app_url, c=THEME, f=FONTS)


def render(events: Sequence[Dict[str, Any]], app_url: Optional[str] = None) -> Dict[str, str]:
    topics = sorted({e["topic"] for e in events})
    subject = (f"trading.ai quant: {len(events)} event(s) - " + ", ".join(SUBJECTS.get(t, t) for t in topics))[:200]
    body = "\n\n".join(describe(e) for e in events)
    if app_url:
        body += f"\n\n--\n{app_url}"
    return {"subject": subject, "body": body, "html": render_html(events, subject, app_url)}


class AlertDispatcher:
    def __init__(self, outbox_repo, send: Optional[Callable[[str, str, str, Optional[str]], None]],
                 recipients: Sequence[str], app_url: Optional[str] = None):
        self.outbox = outbox_repo        # outbox_pending, outbox_mark_published
        self.send = send                 # (to, subject, body, html); None = brak SMTP
        self.recipients = list(recipients)
        self.app_url = app_url

    async def dispatch(self, now_ms: int, limit: int = 200) -> Dict[str, Any]:
        pending = await self.outbox.outbox_pending(limit)
        if not pending:
            return {"events": 0, "sent": 0}
        if self.send is None or not self.recipients:
            logger.warning("Quant alerty: brak SMTP_HOST albo QUANT_ALERT_EMAILS - zdarzenia czekają w outboxie")
            return {"events": len(pending), "sent": 0, "configured": False}
        mail = render(pending, self.app_url)
        sent = 0
        for to in self.recipients:
            try:
                self.send(to, mail["subject"], mail["body"], mail["html"])
                sent += 1
            except Exception as e:
                logger.error(f"Quant alerty: wysyłka do {to} nie powiodła się: {e}")
        if sent:
            await self.outbox.outbox_mark_published([e["id"] for e in pending], now_ms)
        return {"events": len(pending), "sent": sent, "configured": True}
