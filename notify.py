"""
notify.py  —  Discord webhook notifications

order_placed(): fires when an order is placed (request mode or browser mode).
alert():        plain-text warning (logged-out profile, order that needs checking).
Webhook URL is read from secrets.json "monitor_discord_webhook_url"
(falls back to "discord_webhook_url", like monitor.py).
"""

import datetime
import httpx
from bot_secrets import load_secrets

_s = load_secrets()
_WEBHOOK_URL: str = _s.get("monitor_discord_webhook_url") or _s.get("discord_webhook_url") or ""
_SGT = datetime.timezone(datetime.timedelta(hours=8))


def _enabled() -> bool:
    return bool(_WEBHOOK_URL) and "YOUR_WEBHOOK" not in _WEBHOOK_URL


async def _post(payload: dict) -> None:
    if not _enabled():
        return
    try:
        async with httpx.AsyncClient() as client:
            await client.post(_WEBHOOK_URL, json=payload, timeout=5)
    except Exception:
        pass


async def alert(text: str) -> None:
    await _post({"content": text})


async def order_placed(
    task_id: str,
    profile: str,
    url: str,
    qty: int,
    order_id: str = "",
    source: str = "browser",
    link: str = "",
    title: str = "",
    price: str = "",
) -> None:
    """`link`: where to view / pay for the order. `title` / `price`: what the
    checkout page showed (warm buyers know them)."""
    ts = datetime.datetime.now(_SGT).strftime("%d %b %Y %H:%M:%S SGT")
    item_name = url.split("/products/")[-1].split("?")[0]
    fields = [
        {"name": "Task",     "value": task_id,              "inline": True},
        {"name": "Profile",  "value": profile,              "inline": True},
        {"name": "Mode",     "value": source,               "inline": True},
        {"name": "Qty",      "value": str(qty),             "inline": True},
        {"name": "Order ID", "value": order_id or "—",     "inline": True},
        {"name": "Time",     "value": ts,                   "inline": True},
    ]
    if price:
        fields.append({"name": "Total", "value": price, "inline": True})
    fields.append({"name": "Item", "value": f"[{title[:200]}]({url})" if title else url, "inline": False})
    if link:
        fields.append({"name": "Pay / view order", "value": link, "inline": False})
    await _post({"embeds": [{
        "title": "Order Placed!",
        "color": 0x00C853,
        "fields": fields,
        "footer": {"text": item_name},
    }]})
