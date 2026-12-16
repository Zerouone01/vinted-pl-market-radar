"""Polite vinted.pl discovery, seller enrichment, and sold-verification collector."""

from __future__ import annotations

import logging
import random
import sqlite3
import time
from typing import Any
from urllib.parse import urlencode

from curl_cffi import requests

from vinted_pl.analytics import recompute_all_analytics
from vinted_pl.alerts import dispatch_sniper_alerts, send_telegram_notice
from vinted_pl.config import (
    BACKOFF_HOURS_ON_BLOCK,
    DEFAULT_LOCALE_HEADER,
    MAX_REQUEST_DELAY_SEC,
    MIN_REQUEST_DELAY_SEC,
    RECHECK_SCHEDULE_HOURS,
    SWEEP_TARGETS,
    TOP_BRAND_TARGETS,
    VINTED_BASE_URL,
    SweepTarget,
)
from vinted_pl.db import db_session, get_state, init_db, set_state
from vinted_pl.fx import get_fx_map, refresh_fx_rates, to_pln
from vinted_pl.parser import (
    BlockedByProtectionError,
    assert_not_blocked,
    parse_catalog_payload,
    parse_item_detail,
    parse_member_profile,
)

logger = logging.getLogger(__name__)


def _polite_pause(mult: float = 1.0) -> None:
    """Sleep with randomized jitter between HTTP requests."""
    delay = random.uniform(MIN_REQUEST_DELAY_SEC, MAX_REQUEST_DELAY_SEC) * mult
    time.sleep(delay)


def _new_session() -> requests.Session:
    """Create a fresh Chrome-impersonated TLS session pre-warmed on vinted.pl."""
    sess = requests.Session(impersonate="chrome")
    sess.headers.update(
        {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": DEFAULT_LOCALE_HEADER,
            "Referer": f"{VINTED_BASE_URL}/",
        }
    )
    resp = sess.get(f"{VINTED_BASE_URL}/", timeout=20)
    assert_not_blocked(resp.status_code, resp.text, f"{VINTED_BASE_URL}/")
    return sess


def _fetch(sess: requests.Session, url: str) -> requests.Response:
    """Execute a GET request and enforce immediate abort on protection walls."""
    resp = sess.get(url, timeout=22)
    assert_not_blocked(resp.status_code, resp.text, url)
    return resp


def _upsert_catalogs(conn: sqlite3.Connection, catalogs: list[dict[str, Any]], now: int) -> None:
    """Store Vinted PL taxonomy tree nodes returned by /catalog."""
    if not catalogs:
        return
    for row in catalogs:
        conn.execute(
            """
            INSERT INTO catalogs (catalog_id, parent_id, root_id, root_group, title, url, depth, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(catalog_id) DO UPDATE SET
                parent_id = excluded.parent_id,
                root_id = excluded.root_id,
                root_group = excluded.root_group,
                title = excluded.title,
                url = excluded.url,
                depth = excluded.depth,
                updated_at = excluded.updated_at
            """,
            (
                row["catalog_id"],
                row["parent_id"],
                row["root_id"],
                row["root_group"],
                row["title"],
                row["url"],
                row["depth"],
                now,
            ),
        )


def _upsert_discovered_item(
    conn: sqlite3.Connection,
    raw: dict[str, Any],
    target: SweepTarget,
    fx_map: dict[str, float],
    brand_id: int | None,
    now: int,
) -> bool:
    """Insert or refresh an item discovered from /catalog; returns True if newly inserted."""
    item_id = int(raw["item_id"])
    price_pln = to_pln(float(raw["price_amount"]), raw["currency_code"], fx_map)
    total_pln = to_pln(float(raw["total_amount"]), raw["currency_code"], fx_map)
    favs = int(raw["favourite_count"])
    seller_id = raw.get("seller_id")

    cached_country = "??"
    if seller_id:
        srow = conn.execute("SELECT country_code FROM sellers WHERE seller_id = ?", (seller_id,)).fetchone()
        if srow and srow["country_code"]:
            cached_country = str(srow["country_code"])

    existing = conn.execute(
        "SELECT first_price_pln, price_pln, favourite_count, status, root_group, bucket_slug, country_code, last_checked_at FROM items WHERE item_id = ?",
        (item_id,),
    ).fetchone()

    if existing is None:
        first_check = now + int(RECHECK_SCHEDULE_HOURS[0] * 3600)
        conn.execute(
            """
            INSERT INTO items (
                item_id, url, title, brand, brand_id, catalog_id, sweep_catalog_id,
                root_group, bucket_slug, bucket_label, size, condition,
                seller_id, country_code, price_pln, first_price_pln, total_price_pln,
                currency_code, price_cut_pln, price_cut_pct,
                favourite_count, first_fav_count, is_promoted, is_business,
                thumbnail_url, status, first_seen_at, last_seen_at, next_check_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                item_id,
                raw["url"],
                raw["title"],
                raw["brand"],
                brand_id,
                target.catalog_id if target.catalog_id > 0 else None,
                target.catalog_id,
                target.root_group,
                target.bucket_slug,
                target.bucket_label,
                raw.get("size"),
                raw.get("condition"),
                seller_id,
                cached_country,
                price_pln,
                price_pln,
                total_pln,
                raw["currency_code"],
                favs,
                favs,
                raw["is_promoted"],
                raw["is_business"],
                raw.get("thumbnail_url"),
                now,
                now,
                first_check,
            ),
        )
        conn.execute(
            "INSERT INTO item_snapshots (item_id, checked_at, price_pln, favourite_count, status) VALUES (?, ?, ?, ?, 'active')",
            (item_id, now, price_pln, favs),
        )
        return True

    first_price = float(existing["first_price_pln"])
    cut_pln = max(0.0, round(first_price - price_pln, 2))
    cut_pct = round((cut_pln / first_price) * 100.0, 2) if first_price > 0 and cut_pln > 0 else 0.0

    # Preserve specific category bucket if item was already mapped away from generic 'all'
    root_group = existing["root_group"] if existing["root_group"] != "all" else target.root_group
    bucket_slug = existing["bucket_slug"] if existing["bucket_slug"] != "all" else target.bucket_slug
    country_code = existing["country_code"] if existing["country_code"] != "??" else cached_country

    conn.execute(
        """
        UPDATE items SET
            url = ?,
            title = ?,
            brand = CASE WHEN ? != 'Без бренда' THEN ? ELSE brand END,
            brand_id = COALESCE(brand_id, ?),
            catalog_id = COALESCE(catalog_id, NULLIF(?, 0)),
            root_group = ?,
            bucket_slug = ?,
            bucket_label = CASE WHEN ? != 'all' THEN ? ELSE bucket_label END,
            seller_id = COALESCE(seller_id, ?),
            country_code = ?,
            price_pln = ?,
            total_price_pln = ?,
            price_cut_pln = ?,
            price_cut_pct = ?,
            favourite_count = MAX(favourite_count, ?),
            is_promoted = ?,
            thumbnail_url = COALESCE(NULLIF(?, ''), thumbnail_url),
            last_seen_at = ?
        WHERE item_id = ?
        """,
        (
            raw["url"],
            raw["title"],
            raw["brand"],
            raw["brand"],
            brand_id,
            target.catalog_id,
            root_group,
            bucket_slug,
            target.bucket_slug,
            target.bucket_label,
            seller_id,
            country_code,
            price_pln,
            total_pln,
            cut_pln,
            cut_pct,
            favs,
            raw["is_promoted"],
            raw.get("thumbnail_url") or "",
            now,
            item_id,
        ),
    )

    changed = abs(float(existing["price_pln"]) - price_pln) >= 0.01 or int(existing["favourite_count"]) != favs
    stale_snapshot = existing["last_checked_at"] is None or (now - int(existing["last_checked_at"])) >= 10800
    if changed or stale_snapshot:
        conn.execute(
            "INSERT INTO item_snapshots (item_id, checked_at, price_pln, favourite_count, status) VALUES (?, ?, ?, ?, ?)",
            (item_id, now, price_pln, favs, existing["status"]),
        )
    return False


def _enrich_sellers(conn: sqlite3.Connection, sess: requests.Session, limit: int, now: int) -> tuple[int, int]:
    """Fetch country/city metadata for unenriched sellers, prioritizing cross-border signals."""
    rows = conn.execute(
        """
        SELECT DISTINCT i.seller_id,
               MAX(CASE WHEN ABS(i.price_pln - ROUND(i.price_pln)) > 0.02 THEN 1 ELSE 0 END) AS has_fx_cents,
               MAX(i.favourite_count) AS max_fav
        FROM items i
        LEFT JOIN sellers s ON s.seller_id = i.seller_id
        WHERE i.seller_id IS NOT NULL AND (s.seller_id IS NULL OR s.enriched_at < ?)
        GROUP BY i.seller_id
        ORDER BY (has_fx_cents * 3 + max_fav) DESC, MAX(i.first_seen_at) DESC
        LIMIT ?
        """,
        (now - 14 * 86400, limit),
    ).fetchall()

    enriched = 0
    reqs = 0
    for row in rows:
        seller_id = int(row["seller_id"])
        _polite_pause(0.85)
        resp = sess.get(f"{VINTED_BASE_URL}/member/{seller_id}", timeout=20)
        reqs += 1
        assert_not_blocked(resp.status_code, resp.text, f"/member/{seller_id}")
        if resp.status_code == 404:
            conn.execute(
                """
                INSERT OR REPLACE INTO sellers (seller_id, country_code, enriched_at)
                VALUES (?, '??', ?)
                """,
                (seller_id, now),
            )
            continue
        profile = parse_member_profile(resp.text, seller_id)
        if not profile:
            continue
        conn.execute(
            """
            INSERT INTO sellers (
                seller_id, login, country_code, country_title, city, native_currency,
                item_count, taken_item_count, feedback_count, feedback_reputation,
                is_business, profile_url, enriched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(seller_id) DO UPDATE SET
                login = excluded.login,
                country_code = excluded.country_code,
                country_title = excluded.country_title,
                city = excluded.city,
                native_currency = excluded.native_currency,
                item_count = excluded.item_count,
                taken_item_count = excluded.taken_item_count,
                feedback_count = excluded.feedback_count,
                feedback_reputation = excluded.feedback_reputation,
                is_business = excluded.is_business,
                profile_url = excluded.profile_url,
                enriched_at = excluded.enriched_at
            """,
            (
                profile["seller_id"],
                profile["login"],
                profile["country_code"],
                profile["country_title"],
                profile["city"],
                profile["native_currency"],
                profile["item_count"],
                profile["taken_item_count"],
                profile["feedback_count"],
                profile["feedback_reputation"],
                profile["is_business"],
                profile["profile_url"],
                now,
            ),
        )
        conn.execute(
            "UPDATE items SET country_code = ? WHERE seller_id = ?",
            (profile["country_code"], seller_id),
        )
        enriched += 1
    return enriched, reqs


def _recheck_due_items(
    conn: sqlite3.Connection,
    sess: requests.Session,
    fx_map: dict[str, float],
    limit: int,
    now: int,
) -> tuple[int, int, int]:
    """Recheck due items to verify `confirmed_sold` vs `vanished` vs `active`."""
    due_rows = conn.execute(
        """
        SELECT item_id, url, first_seen_at, first_price_pln, price_pln, favourite_count, recheck_stage, status
        FROM items
        WHERE status IN ('active', 'reserved')
          AND (next_check_at IS NULL OR next_check_at <= ?)
        ORDER BY CASE WHEN favourite_count >= 2 THEN 0 ELSE 1 END, next_check_at ASC
        LIMIT ?
        """,
        (now, limit),
    ).fetchall()

    sold_cnt = 0
    vanished_cnt = 0
    reqs = 0

    for row in due_rows:
        item_id = int(row["item_id"])
        rel_url = str(row["url"])
        target_url = rel_url if rel_url.startswith("http") else f"{VINTED_BASE_URL}{rel_url}"
        _polite_pause(0.95)
        resp = sess.get(target_url, timeout=22)
        reqs += 1
        assert_not_blocked(resp.status_code, resp.text, rel_url)

        detail = parse_item_detail(resp.text, resp.status_code, item_id, str(resp.url))
        new_status = detail["status"]

        new_price = float(row["price_pln"])
        if detail.get("price_amount") and detail.get("currency_code"):
            new_price = to_pln(float(detail["price_amount"]), detail["currency_code"], fx_map)
        new_fav = detail["favourite_count"] if detail.get("favourite_count") is not None else int(row["favourite_count"])

        first_price = float(row["first_price_pln"])
        cut_pln = max(0.0, round(first_price - new_price, 2))
        cut_pct = round((cut_pln / first_price) * 100.0, 2) if first_price > 0 and cut_pln > 0 else 0.0

        # Refine first_seen_at backward only if never set before and relative age hint is reliable
        first_seen = int(row["first_seen_at"])
        stage = int(row["recheck_stage"]) + 1
        next_check: int | None = None
        sold_at = None
        vanished_at = None

        if new_status == "confirmed_sold":
            sold_at = now
            sold_cnt += 1
        elif new_status == "vanished":
            vanished_at = now
            vanished_cnt += 1
        elif stage < len(RECHECK_SCHEDULE_HOURS):
            next_check = first_seen + int(RECHECK_SCHEDULE_HOURS[stage] * 3600)
        else:
            next_check = now + 7 * 86400

        # Optional taxonomy refinement if item detail reveals exact leaf catalog_id
        cat_update_group = None
        if detail.get("catalog_id"):
            crow = conn.execute("SELECT root_group FROM catalogs WHERE catalog_id = ?", (detail["catalog_id"],)).fetchone()
            if crow and crow["root_group"] != "other":
                cat_update_group = str(crow["root_group"])

        conn.execute(
            """
            UPDATE items SET
                status = ?,
                catalog_id = COALESCE(catalog_id, ?),
                root_group = COALESCE(?, root_group),
                brand = COALESCE(NULLIF(?, ''), brand),
                brand_id = COALESCE(brand_id, ?),
                price_pln = ?,
                price_cut_pln = ?,
                price_cut_pct = ?,
                favourite_count = MAX(favourite_count, ?),
                last_checked_at = ?,
                next_check_at = ?,
                recheck_stage = ?,
                sold_at = COALESCE(sold_at, ?),
                vanished_at = COALESCE(vanished_at, ?),
                uploaded_hint = COALESCE(?, uploaded_hint)
            WHERE item_id = ?
            """,
            (
                new_status,
                detail.get("catalog_id"),
                cat_update_group,
                detail.get("brand") or "",
                detail.get("brand_id"),
                new_price,
                cut_pln,
                cut_pct,
                new_fav,
                now,
                next_check,
                stage,
                sold_at,
                vanished_at,
                detail.get("uploaded_hint"),
                item_id,
            ),
        )
        conn.execute(
            "INSERT INTO item_snapshots (item_id, checked_at, price_pln, favourite_count, status) VALUES (?, ?, ?, ?, ?)",
            (item_id, now, new_price, new_fav, new_status),
        )

    return sold_cnt, vanished_cnt, reqs


def run_collection(mode: str = "full", ignore_backoff: bool = False) -> dict[str, Any]:
    """Run one complete discovery, seller-enrichment, recheck, and analytics cycle."""
    init_db()
    now = int(time.time())

    with db_session() as conn:
        backoff_str = get_state(conn, "backoff_until", "0") or "0"
        backoff_until = int(backoff_str)
        if not ignore_backoff and backoff_until > now:
            mins = max(1, int((backoff_until - now) / 60))
            logger.warning("Skipping run due to active anti-block cooldown (%s min remaining)", mins)
            return {"status": "cooldown", "remaining_minutes": mins}

        cur = conn.execute(
            "INSERT INTO scrape_runs (mode, started_at, status) VALUES (?, ?, 'running')",
            (mode, now),
        )
        run_id = int(cur.lastrowid)

    reqs = 0
    items_seen = 0
    items_new = 0
    sellers_enriched = 0
    sold_cnt = 0
    vanished_cnt = 0

    try:
        with db_session() as conn:
            fx_map = refresh_fx_rates(conn)

        sess = _new_session()
        reqs += 1

        if mode == "quick":
            targets = SWEEP_TARGETS[:7]
            max_pages_override = 1
            brand_batch = 3
            seller_limit = 12
            recheck_limit = 15
        else:
            targets = SWEEP_TARGETS
            max_pages_override = None
            brand_batch = 6
            seller_limit = 25
            recheck_limit = 30

        catalogs_synced = False

        with db_session() as conn:
            # 1. Category & cluster-wide catalog sweeps
            for target in targets:
                pages = min(target.pages, max_pages_override) if max_pages_override else target.pages
                for page in range(1, pages + 1):
                    params: list[tuple[str, str]] = [("order", "newest_first"), ("page", str(page))]
                    if target.catalog_id > 0:
                        params.append(("catalog[]", str(target.catalog_id)))
                    url = f"{VINTED_BASE_URL}/catalog?{urlencode(params)}"
                    _polite_pause(0.9)
                    resp = _fetch(sess, url)
                    reqs += 1
                    parsed = parse_catalog_payload(resp.text)
                    if not catalogs_synced and parsed["catalogs"]:
                        _upsert_catalogs(conn, parsed["catalogs"], now)
                        catalogs_synced = True
                    for item in parsed["items"]:
                        items_seen += 1
                        if _upsert_discovered_item(conn, item, target, fx_map, None, now):
                            items_new += 1

            # 2. Rotating top-brands sweep so major brands build deep liquidity slices
            cursor = int(get_state(conn, "brand_cursor", "0") or "0")
            brand_target_generic = SweepTarget(0, "all", "all", "Весь поток кластера", pages=1)
            for offset in range(brand_batch):
                idx = (cursor + offset) % len(TOP_BRAND_TARGETS)
                brand_id, brand_name = TOP_BRAND_TARGETS[idx]
                params = [("brand_ids[]", str(brand_id)), ("order", "newest_first"), ("page", "1")]
                url = f"{VINTED_BASE_URL}/catalog?{urlencode(params)}"
                _polite_pause(0.95)
                resp = _fetch(sess, url)
                reqs += 1
                parsed = parse_catalog_payload(resp.text)
                for item in parsed["items"]:
                    # Ensure brand title is normalized when returned cleanly by brand search
                    if item["brand"] == "Без бренда":
                        item["brand"] = brand_name
                    items_seen += 1
                    if _upsert_discovered_item(conn, item, brand_target_generic, fx_map, brand_id, now):
                        items_new += 1
            set_state(conn, "brand_cursor", str((cursor + brand_batch) % len(TOP_BRAND_TARGETS)))

            # 3. Enrich uncached sellers (country_code + city across the 13 PL cluster countries)
            sellers_enriched, s_reqs = _enrich_sellers(conn, sess, seller_limit, now)
            reqs += s_reqs

            # 4. Recheck due active items to verify confirmed_sold vs vanished
            sold_cnt, vanished_cnt, r_reqs = _recheck_due_items(conn, sess, fx_map, recheck_limit, now)
            reqs += r_reqs

            # 5. Materialize slice_stats, spread_stats, and send Telegram sniper alerts
            summary = recompute_all_analytics(conn)
            alerts_sent = dispatch_sniper_alerts(conn)

            conn.execute(
                """
                UPDATE scrape_runs SET
                    finished_at = ?, requests_made = ?, items_seen = ?, items_new = ?,
                    items_sold = ?, items_vanished = ?, sellers_enriched = ?, status = 'ok'
                WHERE run_id = ?
                """,
                (int(time.time()), reqs, items_seen, items_new, sold_cnt, vanished_cnt, sellers_enriched, run_id),
            )
            set_state(conn, "backoff_until", "0")

        return {
            "status": "ok",
            "run_id": run_id,
            "mode": mode,
            "requests_made": reqs,
            "items_seen": items_seen,
            "items_new": items_new,
            "items_sold": sold_cnt,
            "items_vanished": vanished_cnt,
            "sellers_enriched": sellers_enriched,
            "alerts_sent": alerts_sent,
            "analytics": summary,
        }

    except BlockedByProtectionError as exc:
        pause_until = int(time.time() + BACKOFF_HOURS_ON_BLOCK * 3600)
        logger.error("Blocked by Vinted protection: %s", exc)
        with db_session() as conn:
            set_state(conn, "backoff_until", str(pause_until))
            conn.execute(
                """
                UPDATE scrape_runs SET
                    finished_at = ?, requests_made = ?, items_seen = ?, items_new = ?,
                    status = 'blocked_backoff', error_message = ?
                WHERE run_id = ?
                """,
                (int(time.time()), reqs, items_seen, items_new, str(exc), run_id),
            )
        send_telegram_notice(
            f"⚠️ <b>Vinted PL Analytics:</b> обнаружен блок/капча ({exc}). "
            f"Сбор поставлен на паузу на {BACKOFF_HOURS_ON_BLOCK:.0f} ч."
        )
        return {"status": "blocked_backoff", "error": str(exc), "backoff_until": pause_until}

    except Exception as exc:
        logger.exception("Collector error")
        with db_session() as conn:
            conn.execute(
                """
                UPDATE scrape_runs SET
                    finished_at = ?, requests_made = ?, items_seen = ?, items_new = ?,
                    status = 'error', error_message = ?
                WHERE run_id = ?
                """,
                (int(time.time()), reqs, items_seen, items_new, str(exc)[:500], run_id),
            )
        return {"status": "error", "error": str(exc)}
