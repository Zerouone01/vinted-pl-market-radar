"""Analytical engine: slice metrics, 72h cohorts, brand leaderboards, and cross-country spreads."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from typing import Any

from vinted_pl.config import (
    MIN_SLICE_ITEMS_RATING,
    MIN_SPREAD_COUNTRY_ITEMS,
    PL_CLUSTER_COUNTRIES,
    PRIOR_SOLD_WINDOW_DAYS,
    RECENT_SOLD_WINDOW_DAYS,
    SEEN_72H_THRESHOLD_HOURS,
)
from vinted_pl.fx import get_fx_map, pln_to_eur


def quantile(sorted_vals: list[float], q: float) -> float | None:
    """Compute linear-interpolated quantile in [0, 1] on pre-sorted values."""
    n = len(sorted_vals)
    if n == 0:
        return None
    if n == 1:
        return round(sorted_vals[0], 2)
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


def compute_price_band(prices: list[float]) -> tuple[float | None, float | None, float | None]:
    """Return `(median, popular_lo_q25, popular_hi_q75)` in PLN."""
    valid = sorted(p for p in prices if p > 0)
    if not valid:
        return None, None, None
    return quantile(valid, 0.50), quantile(valid, 0.25), quantile(valid, 0.75)


def compute_item_velocity(row: sqlite3.Row | dict[str, Any], now: int) -> tuple[float, float]:
    """Return `(observed_hours, fav_per_hour)` safely avoiding tiny-denominator spikes."""
    first_seen = int(row["first_seen_at"])
    end_ts = int(row["sold_at"] or row["last_seen_at"] or now)
    raw_hours = max(0.0, (end_ts - first_seen) / 3600.0)
    observed_h = round(max(raw_hours, 0.1), 2)
    denom_h = max(raw_hours, 0.5)
    fav_per_h = round(int(row["favourite_count"]) / denom_h, 2)
    return observed_h, fav_per_h


def _build_slice_row(
    country_scope: str,
    root_group: str,
    bucket_slug: str,
    bucket_label: str,
    brand: str,
    rows: list[sqlite3.Row],
    now: int,
) -> dict[str, Any] | None:
    """Aggregate raw item rows into a materialized slice record."""
    if len(rows) < MIN_SLICE_ITEMS_RATING:
        return None

    active_cnt = 0
    sold_cnt = 0
    reserved_cnt = 0
    vanished_cnt = 0

    prices: list[float] = []
    sold_hours: list[float] = []
    fav_rates: list[float] = []
    obs_hours_list: list[float] = []

    cohort_72h_total = 0
    cohort_72h_sold = 0

    cutoff_72h = now - int(SEEN_72H_THRESHOLD_HOURS * 3600)
    recent_cut = now - RECENT_SOLD_WINDOW_DAYS * 86400
    prior_cut = now - PRIOR_SOLD_WINDOW_DAYS * 86400
    recent_sold = 0
    prior_sold = 0

    for r in rows:
        st = str(r["status"])
        if st == "vanished":
            vanished_cnt += 1
            continue
        if st == "confirmed_sold":
            sold_cnt += 1
        elif st == "reserved":
            reserved_cnt += 1
        else:
            active_cnt += 1

        prices.append(float(r["price_pln"]))
        obs_h, fav_h = compute_item_velocity(r, now)
        obs_hours_list.append(obs_h)
        fav_rates.append(fav_h)

        first_seen = int(r["first_seen_at"])
        sold_at = int(r["sold_at"]) if r["sold_at"] is not None else None
        if st == "confirmed_sold" and sold_at is not None:
            hrs = max(0.25, (sold_at - first_seen) / 3600.0)
            sold_hours.append(hrs)
            if sold_at >= recent_cut:
                recent_sold += 1
            elif sold_at >= prior_cut:
                prior_sold += 1

        # Strict unbiased 72h cohort: only items first seen >= 72h ago
        if first_seen <= cutoff_72h:
            cohort_72h_total += 1
            if st == "confirmed_sold" and sold_at is not None and (sold_at - first_seen) <= 72 * 3600:
                cohort_72h_sold += 1

    valid_total = active_cnt + sold_cnt + reserved_cnt
    if valid_total < MIN_SLICE_ITEMS_RATING:
        return None

    sell_through = round(sold_cnt / valid_total, 4) if valid_total > 0 else 0.0
    med_price, pop_lo, pop_hi = compute_price_band(prices)
    sold_hours_sorted = sorted(sold_hours)
    med_sold_h = quantile(sold_hours_sorted, 0.50)

    pct_3d = round((cohort_72h_sold / cohort_72h_total) * 100.0, 1) if cohort_72h_total >= 3 else None
    avg_fav_h = round(sum(fav_rates) / len(fav_rates), 2) if fav_rates else 0.0
    avg_obs_h = round(sum(obs_hours_list) / len(obs_hours_list), 1) if obs_hours_list else 0.0

    # Daily sale rate change (last 3d vs prior 4d)
    trend_pct: float | None = None
    if prior_sold > 0 or recent_sold > 0:
        recent_rate = recent_sold / max(1, RECENT_SOLD_WINDOW_DAYS)
        prior_days = max(1, PRIOR_SOLD_WINDOW_DAYS - RECENT_SOLD_WINDOW_DAYS)
        prior_rate = prior_sold / prior_days
        if prior_rate > 0:
            trend_pct = round(((recent_rate - prior_rate) / prior_rate) * 100.0, 1)
        elif recent_sold >= 2:
            trend_pct = 100.0

    # Composite liquidity score combining demand velocity, sell-through, and volume
    vol_bonus = min(valid_total, 200) ** 0.5
    score = round((sell_through * 60.0 + min(avg_fav_h, 25.0) * 2.2) * (1.0 + vol_bonus * 0.12), 2)

    slice_key = f"{country_scope}|{root_group}|{bucket_slug}|{brand}"
    return {
        "slice_key": slice_key,
        "country_scope": country_scope,
        "root_group": root_group,
        "bucket_slug": bucket_slug,
        "bucket_label": bucket_label,
        "brand": brand,
        "active_count": active_cnt,
        "sold_count": sold_cnt,
        "reserved_count": reserved_cnt,
        "vanished_count": vanished_cnt,
        "sell_through": sell_through,
        "median_price_pln": med_price,
        "popular_lo_pln": pop_lo,
        "popular_hi_pln": pop_hi,
        "median_sold_hours": med_sold_h,
        "cohort_72h_total": cohort_72h_total,
        "cohort_72h_sold": cohort_72h_sold,
        "pct_3d": pct_3d,
        "avg_fav_per_h": avg_fav_h,
        "avg_observed_h": avg_obs_h,
        "trend_pct": trend_pct,
        "score": score,
        "updated_at": now,
    }


def recompute_all_analytics(conn: sqlite3.Connection) -> dict[str, int]:
    """Rebuild `slice_stats` and `spread_stats` tables cleanly inside the open transaction."""
    now = int(time.time())
    all_rows = conn.execute(
        """
        SELECT item_id, brand, root_group, bucket_slug, bucket_label, country_code,
               price_pln, favourite_count, status, first_seen_at, last_seen_at, sold_at
        FROM items
        WHERE brand != ''
        """
    ).fetchall()

    # Group into:
    # 1) Exact (country_scope, root_group, bucket_slug, brand)
    # 2) Cluster-wide top brand summary ('ALL', 'all', 'all', brand)
    # 3) Category-wide summary across all brands ('ALL', root_group, bucket_slug, 'ВСЕ БРЕНДЫ')
    grouped: dict[tuple[str, str, str, str], list[sqlite3.Row]] = defaultdict(list)
    label_lookup: dict[tuple[str, str], str] = {}
    spread_groups: dict[tuple[str, str, str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))

    for row in all_rows:
        brand = str(row["brand"] or "Без бренда")
        rgroup = str(row["root_group"] or "other")
        bslug = str(row["bucket_slug"] or "other")
        blabel = str(row["bucket_label"] or "Прочее")
        cc = str(row["country_code"] or "??")
        label_lookup[(rgroup, bslug)] = blabel

        if brand != "Без бренда":
            grouped[("ALL", "all", "all", brand)].append(row)
            if rgroup != "all":
                grouped[("ALL", rgroup, bslug, brand)].append(row)
            if cc != "??":
                grouped[(cc, "all", "all", brand)].append(row)
                if rgroup != "all":
                    grouped[(cc, rgroup, bslug, brand)].append(row)

            # Collect verified prices for cross-country arbitrage spreads
            if str(row["status"]) != "vanished" and cc in PL_CLUSTER_COUNTRIES:
                spread_groups[("all", "all", "Весь кластер", brand)][cc].append(float(row["price_pln"]))
                if rgroup != "all":
                    spread_groups[(rgroup, bslug, blabel, brand)][cc].append(float(row["price_pln"]))

        if rgroup != "all":
            grouped[("ALL", rgroup, bslug, "ВСЕ БРЕНДЫ")].append(row)

    conn.execute("DELETE FROM slice_stats")
    slices_written = 0
    for (cscope, rgroup, bslug, brand), bucket_rows in grouped.items():
        blabel = "Все категории" if bslug == "all" else label_lookup.get((rgroup, bslug), bslug)
        agg = _build_slice_row(cscope, rgroup, bslug, blabel, brand, bucket_rows, now)
        if agg is None:
            continue
        conn.execute(
            """
            INSERT INTO slice_stats (
                slice_key, country_scope, root_group, bucket_slug, bucket_label, brand,
                active_count, sold_count, reserved_count, vanished_count,
                sell_through, median_price_pln, popular_lo_pln, popular_hi_pln,
                median_sold_hours, cohort_72h_total, cohort_72h_sold, pct_3d,
                avg_fav_per_h, avg_observed_h, trend_pct, score, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                agg["slice_key"],
                agg["country_scope"],
                agg["root_group"],
                agg["bucket_slug"],
                agg["bucket_label"],
                agg["brand"],
                agg["active_count"],
                agg["sold_count"],
                agg["reserved_count"],
                agg["vanished_count"],
                agg["sell_through"],
                agg["median_price_pln"],
                agg["popular_lo_pln"],
                agg["popular_hi_pln"],
                agg["median_sold_hours"],
                agg["cohort_72h_total"],
                agg["cohort_72h_sold"],
                agg["pct_3d"],
                agg["avg_fav_per_h"],
                agg["avg_observed_h"],
                agg["trend_pct"],
                agg["score"],
                agg["updated_at"],
            ),
        )
        slices_written += 1

    # Recompute cross-country price spreads
    conn.execute("DELETE FROM spread_stats")
    spreads_written = 0
    for (rgroup, bslug, blabel, brand), by_cc in spread_groups.items():
        country_medians: list[tuple[str, float, int]] = []
        breakdown: dict[str, dict[str, Any]] = {}
        for cc, cprices in by_cc.items():
            if len(cprices) < MIN_SPREAD_COUNTRY_ITEMS:
                continue
            med, lo, hi = compute_price_band(cprices)
            if med is None or med <= 0:
                continue
            country_medians.append((cc, med, len(cprices)))
            breakdown[cc] = {"median_pln": med, "lo_pln": lo, "hi_pln": hi, "count": len(cprices)}

        if len(country_medians) < 2:
            continue
        country_medians.sort(key=lambda x: x[1])
        cheap_cc, cheap_med, cheap_cnt = country_medians[0]
        exp_cc, exp_med, exp_cnt = country_medians[-1]
        if cheap_med <= 0 or exp_med <= cheap_med:
            continue
        gap_pct = round(((exp_med - cheap_med) / cheap_med) * 100.0, 1)
        if gap_pct < 5.0:
            continue

        spread_key = f"{rgroup}|{bslug}|{brand}"
        conn.execute(
            """
            INSERT INTO spread_stats (
                spread_key, root_group, bucket_slug, bucket_label, brand,
                cheap_country, expensive_country, cheap_median_pln, expensive_median_pln,
                gap_pct, cheap_sample, expensive_sample, country_breakdown_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                spread_key,
                rgroup,
                bslug,
                blabel,
                brand,
                cheap_cc,
                exp_cc,
                cheap_med,
                exp_med,
                gap_pct,
                cheap_cnt,
                exp_cnt,
                json.dumps(breakdown, ensure_ascii=False),
                now,
            ),
        )
        spreads_written += 1

    return {"slices_written": slices_written, "spreads_written": spreads_written, "items_scanned": len(all_rows)}


def get_overview_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return high-level cluster health, status mix, top countries, and category volume."""
    fx_map = get_fx_map(conn)
    counts_row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_items,
            SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_items,
            SUM(CASE WHEN status = 'confirmed_sold' THEN 1 ELSE 0 END) AS sold_items,
            SUM(CASE WHEN status = 'reserved' THEN 1 ELSE 0 END) AS reserved_items,
            SUM(CASE WHEN status = 'vanished' THEN 1 ELSE 0 END) AS vanished_items,
            COUNT(DISTINCT CASE WHEN brand != 'Без бренда' THEN brand END) AS unique_brands,
            COUNT(DISTINCT seller_id) AS unique_sellers
        FROM items
        """
    ).fetchone()

    countries = conn.execute(
        """
        SELECT country_code, COUNT(*) AS item_count,
               SUM(CASE WHEN status = 'confirmed_sold' THEN 1 ELSE 0 END) AS sold_count,
               ROUND(AVG(price_pln), 1) AS avg_price_pln
        FROM items
        WHERE country_code != '??' AND status != 'vanished'
        GROUP BY country_code
        ORDER BY item_count DESC
        """
    ).fetchall()

    categories = conn.execute(
        """
        SELECT root_group, bucket_slug, bucket_label,
               COUNT(*) AS total_count,
               SUM(CASE WHEN status = 'confirmed_sold' THEN 1 ELSE 0 END) AS sold_count,
               ROUND(AVG(price_pln), 1) AS avg_price_pln
        FROM items
        WHERE status != 'vanished' AND bucket_slug != 'all'
        GROUP BY root_group, bucket_slug, bucket_label
        ORDER BY total_count DESC
        LIMIT 20
        """
    ).fetchall()

    last_run = conn.execute(
        "SELECT * FROM scrape_runs ORDER BY run_id DESC LIMIT 1"
    ).fetchone()

    return {
        "totals": dict(counts_row) if counts_row else {},
        "countries": [
            {
                "country_code": r["country_code"],
                "name": PL_CLUSTER_COUNTRIES.get(r["country_code"], {}).get("name", r["country_code"]),
                "flag": PL_CLUSTER_COUNTRIES.get(r["country_code"], {}).get("flag", ""),
                "item_count": r["item_count"],
                "sold_count": r["sold_count"],
                "avg_price_pln": r["avg_price_pln"],
                "avg_price_eur": pln_to_eur(r["avg_price_pln"], fx_map),
            }
            for r in countries
        ],
        "categories": [dict(r) for r in categories],
        "last_run": dict(last_run) if last_run else None,
        "fx_rates": fx_map,
    }


def query_rating_grid(
    conn: sqlite3.Connection,
    country_scope: str = "ALL",
    root_group: str = "all",
    bucket_slug: str = "all",
    search: str = "",
    sort: str = "score",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Query materialized `slice_stats` grid with filters matching Vendly UI."""
    fx_map = get_fx_map(conn)
    where = ["country_scope = ?", "brand != 'ВСЕ БРЕНДЫ'"]
    params: list[Any] = [country_scope]

    if root_group == "all" and bucket_slug == "all":
        # Show brand-wide aggregated slices when looking at All Categories
        where.append("root_group = 'all' AND bucket_slug = 'all'")
    else:
        if root_group != "all":
            where.append("root_group = ?")
            params.append(root_group)
        if bucket_slug != "all":
            where.append("bucket_slug = ?")
            params.append(bucket_slug)
        elif root_group != "all":
            where.append("bucket_slug != 'all'")

    if search.strip():
        where.append("LOWER(brand) LIKE ?")
        params.append(f"%{search.strip().lower()}%")

    order_map = {
        "score": "score DESC, (active_count + sold_count) DESC",
        "sell_through": "sell_through DESC, sold_count DESC, avg_fav_per_h DESC",
        "fav_per_h": "avg_fav_per_h DESC, (active_count + sold_count) DESC",
        "volume": "(active_count + sold_count + reserved_count) DESC, avg_fav_per_h DESC",
        "median_desc": "median_price_pln DESC",
        "median_asc": "median_price_pln ASC",
        "trend": "COALESCE(trend_pct, -999) DESC, score DESC",
    }
    order_sql = order_map.get(sort, order_map["score"])

    rows = conn.execute(
        f"""
        SELECT * FROM slice_stats
        WHERE {' AND '.join(where)}
        ORDER BY {order_sql}
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()

    out = []
    for r in rows:
        d = dict(r)
        d["median_price_eur"] = pln_to_eur(d["median_price_pln"], fx_map)
        d["popular_lo_eur"] = pln_to_eur(d["popular_lo_pln"], fx_map)
        d["popular_hi_eur"] = pln_to_eur(d["popular_hi_pln"], fx_map)
        d["total_items"] = d["active_count"] + d["sold_count"] + d["reserved_count"]
        out.append(d)
    return out


def query_feed(
    conn: sqlite3.Connection,
    kind: str,
    country_scope: str = "ALL",
    root_group: str = "all",
    bucket_slug: str = "all",
    brand: str = "",
    cut_only: bool = False,
    min_price: float | None = None,
    max_price: float | None = None,
    limit: int = 80,
) -> list[dict[str, Any]]:
    """Query `fast` (sold velocity), `hot` (active demand), or `reco` (undervalued deals)."""
    now = int(time.time())
    fx_map = get_fx_map(conn)

    where = ["i.status != 'vanished'"]
    params: list[Any] = []

    if kind == "fast":
        where.append("i.status = 'confirmed_sold'")
    elif kind == "hot":
        where.append("i.status IN ('active', 'reserved')")
    elif kind == "reco":
        where.append("i.status = 'active'")
        where.append("s.median_price_pln IS NOT NULL")
        where.append("i.price_pln <= s.median_price_pln * 0.72")
    if country_scope != "ALL":
        where.append("i.country_code = ?")
        params.append(country_scope)
    if root_group != "all":
        where.append("i.root_group = ?")
        params.append(root_group)
    if bucket_slug != "all":
        where.append("i.bucket_slug = ?")
        params.append(bucket_slug)
    if brand.strip():
        where.append("LOWER(i.brand) LIKE ?")
        params.append(f"%{brand.strip().lower()}%")
    if cut_only:
        where.append("i.price_cut_pln > 0")
    if min_price is not None:
        where.append("i.price_pln >= ?")
        params.append(min_price)
    if max_price is not None:
        where.append("i.price_pln <= ?")
        params.append(max_price)

    rows = conn.execute(
        f"""
        SELECT i.*,
               s.median_price_pln AS slice_median_pln,
               s.sell_through AS slice_sell_through,
               s.popular_lo_pln AS slice_lo_pln,
               s.popular_hi_pln AS slice_hi_pln
        FROM items i
        LEFT JOIN slice_stats s
          ON s.country_scope = 'ALL'
         AND s.root_group = 'all'
         AND s.bucket_slug = 'all'
         AND s.brand = i.brand
        WHERE {' AND '.join(where)}
        ORDER BY i.favourite_count DESC, i.first_seen_at DESC
        LIMIT ?
        """,
        (*params, limit * 3),
    ).fetchall()

    enriched: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        obs_h, fav_h = compute_item_velocity(r, now)
        d["observed_h"] = obs_h
        d["fav_per_h"] = fav_h
        d["price_eur"] = pln_to_eur(d["price_pln"], fx_map)
        med = d.get("slice_median_pln")
        d["discount_vs_median_pct"] = round(((med - d["price_pln"]) / med) * 100.0, 1) if med and med > 0 else None
        enriched.append(d)

    if kind == "fast":
        enriched.sort(key=lambda x: (x["fav_per_h"], -(x["sold_at"] or 0)), reverse=True)
    elif kind == "reco":
        enriched.sort(
            key=lambda x: ((x.get("discount_vs_median_pct") or 0.0) * 0.6 + x["fav_per_h"] * 4.0),
            reverse=True,
        )
    else:
        enriched.sort(key=lambda x: (x["fav_per_h"], x["favourite_count"], x["price_cut_pct"]), reverse=True)

    return enriched[:limit]


def query_slice_detail(
    conn: sqlite3.Connection,
    country_scope: str,
    root_group: str,
    bucket_slug: str,
    brand: str,
) -> dict[str, Any]:
    """Return slice KPIs, per-country breakdown, and top active/sold examples for modal drilldown."""
    now = int(time.time())
    fx_map = get_fx_map(conn)

    slice_row = conn.execute(
        """
        SELECT * FROM slice_stats
        WHERE country_scope = ? AND root_group = ? AND bucket_slug = ? AND brand = ?
        """,
        (country_scope, root_group, bucket_slug, brand),
    ).fetchone()

    where = ["brand = ?", "status != 'vanished'"]
    params: list[Any] = [brand]
    if country_scope != "ALL":
        where.append("country_code = ?")
        params.append(country_scope)
    if root_group != "all":
        where.append("root_group = ?")
        params.append(root_group)
    if bucket_slug != "all":
        where.append("bucket_slug = ?")
        params.append(bucket_slug)

    items = conn.execute(
        f"""
        SELECT * FROM items
        WHERE {' AND '.join(where)}
        ORDER BY favourite_count DESC, first_seen_at DESC
        LIMIT 80
        """,
        tuple(params),
    ).fetchall()

    by_country: dict[str, list[sqlite3.Row]] = defaultdict(list)
    sample_items: list[dict[str, Any]] = []
    for r in items:
        cc = str(r["country_code"] or "??")
        by_country[cc].append(r)
        obs_h, fav_h = compute_item_velocity(r, now)
        d = dict(r)
        d["observed_h"] = obs_h
        d["fav_per_h"] = fav_h
        d["price_eur"] = pln_to_eur(d["price_pln"], fx_map)
        sample_items.append(d)

    sample_items.sort(key=lambda x: (1 if x["status"] == "confirmed_sold" else 0, x["fav_per_h"]), reverse=True)

    countries_breakdown = []
    for cc, crows in sorted(by_country.items(), key=lambda kv: len(kv[1]), reverse=True):
        med, lo, hi = compute_price_band([float(x["price_pln"]) for x in crows])
        sold_n = sum(1 for x in crows if x["status"] == "confirmed_sold")
        countries_breakdown.append(
            {
                "country_code": cc,
                "name": PL_CLUSTER_COUNTRIES.get(cc, {}).get("name", "Ожидает проверки" if cc == "??" else cc),
                "flag": PL_CLUSTER_COUNTRIES.get(cc, {}).get("flag", "🌐"),
                "count": len(crows),
                "sold_count": sold_n,
                "median_price_pln": med,
                "median_price_eur": pln_to_eur(med, fx_map),
                "popular_lo_pln": lo,
                "popular_hi_pln": hi,
            }
        )

    s_dict = dict(slice_row) if slice_row else {}
    if s_dict:
        s_dict["median_price_eur"] = pln_to_eur(s_dict.get("median_price_pln"), fx_map)
        s_dict["popular_lo_eur"] = pln_to_eur(s_dict.get("popular_lo_pln"), fx_map)
        s_dict["popular_hi_eur"] = pln_to_eur(s_dict.get("popular_hi_pln"), fx_map)

    return {
        "slice": s_dict,
        "countries": countries_breakdown,
        "items": sample_items[:36],
    }
