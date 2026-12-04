"""
Alerty e-mail z quant_outbox (Observer przez transactional outbox, sekcja 12 projektu).

Zdarzenia: formula.promoted, formula.retired, formula.retire_suggested (live), rebalance.failed,
stale_data, daily_loss, turnover_spike, kill_switch. Jeden mail zbiorczy na przebieg do adresów z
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
}


def recipients_from_env() -> List[str]:
    return [a.strip() for a in os.getenv("QUANT_ALERT_EMAILS", "").split(",") if a.strip()]


def describe(event: Dict[str, Any]) -> str:
    p = event.get("payload_json") or {}
    at = datetime.fromtimestamp(int(event["at"]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    topic = event["topic"]
    if topic.startswith("formula."):
        head = f"#{p.get('formula_id')} {p.get('from_status', '')} -> {p.get('to_status', '')}".strip()
        return f"[{at}] {SUBJECTS.get(topic, topic)}: {head}\n  {p.get('formula')}\n  reason: {p.get('reason')}"
    details = ", ".join(f"{k}={v}" for k, v in p.items() if k != "account_id")
    return f"[{at}] {SUBJECTS.get(topic, topic)} (account {p.get('account_id')}): {details}"


def render(events: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    topics = sorted({e["topic"] for e in events})
    subject = f"trading.ai quant: {len(events)} event(s) - " + ", ".join(SUBJECTS.get(t, t) for t in topics)
    return {"subject": subject[:200], "body": "\n\n".join(describe(e) for e in events)}


class AlertDispatcher:
    def __init__(self, outbox_repo, send: Optional[Callable[[str, str, str], None]],
                 recipients: Sequence[str]):
        self.outbox = outbox_repo        # outbox_pending, outbox_mark_published
        self.send = send                 # (to, subject, body); None = brak SMTP
        self.recipients = list(recipients)

    async def dispatch(self, now_ms: int, limit: int = 200) -> Dict[str, Any]:
        pending = await self.outbox.outbox_pending(limit)
        if not pending:
            return {"events": 0, "sent": 0}
        if self.send is None or not self.recipients:
            logger.warning("Quant alerty: brak SMTP_HOST albo QUANT_ALERT_EMAILS - zdarzenia czekają w outboxie")
            return {"events": len(pending), "sent": 0, "configured": False}
        mail = render(pending)
        sent = 0
        for to in self.recipients:
            try:
                self.send(to, mail["subject"], mail["body"])
                sent += 1
            except Exception as e:
                logger.error(f"Quant alerty: wysyłka do {to} nie powiodła się: {e}")
        if sent:
            await self.outbox.outbox_mark_published([e["id"] for e in pending], now_ms)
        return {"events": len(pending), "sent": sent, "configured": True}
