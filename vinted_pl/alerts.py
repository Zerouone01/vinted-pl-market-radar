"""Telegram sniper alerts and protection-backoff notifications via ~/.config/kurier/.env."""

from __future__ import annotations

import html
import logging
import os
import sqlite3
import time
from pathlib import Path

import httpx

from vinted_pl.analytics import compute_item_velocity
from vinted_pl.config import (
    SNIPER_MIN_SELL_THROUGH,
    SNIPER_MIN_SLICE_SOLD,
    SNIPER_PRICE_RATIO,
    VINTED_BASE_URL,
)

logger = logging.getLogger(__name__)
ENV_PATH = Path(os.path.expanduser("~/.config/kurier/.env"))


def _load_tg_credentials() -> tuple[str | None, str | None]:
    """Read TG_BOT_TOKEN and TG_CHAT_ID from ~/.config/kurier/.env or environment."""
    token = os.environ.get("TG_BOT_TOKEN")
    chat_id = os.environ.get("TG_CHAT_ID")
    if token and chat_id:
        return token, chat_id
    if not ENV_PATH.exists():
        return None, None
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "TG_BOT_TOKEN":
            token = v.strip().strip('"').strip("'")
        elif k.strip() == "TG_CHAT_ID":
            chat_id = v.strip().strip('"').strip("'")
    return token, chat_id


def send_telegram_notice(text: str) -> bool:
    """Send a Telegram HTML message to; fails softly if offline or unconfigured."""
    token, chat_id = _load_tg_credentials()
    if not token or not chat_id:
        logger.debug("Telegram credentials not found in %s; skipping alert", ENV_PATH)
        return False
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
            timeout=12.0,
        )
        return resp.status_code == 200 and bool(resp.json().get("ok"))
    except Exception as exc:
        logger.warning("Telegram send failed: %s", exc)
        return False


def dispatch_sniper_alerts(conn: sqlite3.Connection, max_per_run: int = 5) -> int:
    """Send deduplicated alerts for steeply undervalued active listings on liquid slices."""
    now = int(time.time())
    rows = conn.execute(
        """
        SELECT i.item_id, i.url, i.title, i.brand, i.size, i.country_code,
               i.price_pln, i.favourite_count, i.first_seen_at, i.last_seen_at, i.sold_at,
               s.median_price_pln, s.sell_through, s.sold_count, s.bucket_label
        FROM items i
        JOIN slice_stats s
          ON s.country_scope = 'ALL'
         AND s.root_group = 'all'
         AND s.bucket_slug = 'all'
         AND s.brand = i.brand
        WHERE i.status = 'active'
          AND i.brand != 'Без бренда'
          AND s.median_price_pln IS NOT NULL
          AND i.price_pln <= s.median_price_pln * ?
          AND (
              (s.sold_count >= ? AND s.sell_through >= ?)
              OR i.favourite_count >= 6
          )
        ORDER BY (s.median_price_pln - i.price_pln) / s.median_price_pln DESC, i.favourite_count DESC
        LIMIT 25
        """,
        (SNIPER_PRICE_RATIO, SNIPER_MIN_SLICE_SOLD, SNIPER_MIN_SELL_THROUGH),
    ).fetchall()

    sent = 0
    for r in rows:
        if sent >= max_per_run:
            break
        item_id = int(r["item_id"])
        price_pln = float(r["price_pln"])
        alert_key = f"sniper|{item_id}|{price_pln:.2f}"
        already = conn.execute("SELECT 1 FROM alert_history WHERE alert_key = ?", (alert_key,)).fetchone()
        if already:
            continue

        med = float(r["median_price_pln"])
        discount_pct = int(round(((med - price_pln) / med) * 100.0))
        _, fav_h = compute_item_velocity(r, now)
        full_url = f"{VINTED_BASE_URL}{r['url']}" if str(r["url"]).startswith("/") else str(r["url"])
        size_part = f" ({html.escape(str(r['size']))})" if r["size"] else ""
        cc_part = f"[{r['country_code']}] " if r["country_code"] != "??" else ""

        msg = (
            f"🎯 <b>Снайпер Vinted PL (-{discount_pct}% от медианы)</b>\n"
            f"<b>{html.escape(str(r['brand']))}</b>{size_part} — {cc_part}{html.escape(str(r['title']))}\n"
            f"Цена: <b>{price_pln:.0f} PLN</b> (медиана {med:.0f} PLN)\n"
            f"Спрос: ❤️ {r['favourite_count']} ({fav_h}/ч) · Ликвидность: {int(round(r['sell_through']*100))}%\n"
            f"<a href=\"{html.escape(full_url)}\">Открыть лот на Vinted</a>"
        )
        ok = send_telegram_notice(msg)
        if ok:
            conn.execute(
                "INSERT INTO alert_history (alert_key, item_id, kind, sent_at, message) VALUES (?, ?, 'sniper', ?, ?)",
                (alert_key, item_id, now, msg),
            )
            sent += 1

    return sent
