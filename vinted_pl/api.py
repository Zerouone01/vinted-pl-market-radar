"""Local FastAPI server strictly bound to 127.0.0.1 for personal Vinted PL analytics."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from vinted_pl.analytics import (
    get_overview_stats,
    query_feed,
    query_rating_grid,
    query_slice_detail,
    recompute_all_analytics,
)
from vinted_pl.collector import run_collection
from vinted_pl.config import (
    PL_CLUSTER_COUNTRIES,
    ROOT_GROUP_LABELS,
    STATIC_DIR,
    SWEEP_TARGETS,
)
from vinted_pl.db import db_session, get_state, init_db
from vinted_pl.fx import get_fx_map, pln_to_eur

app = FastAPI(title="Vinted PL Cluster Analytics", version="0.1.0")
_collect_lock = threading.Lock()
_collect_running = False


@app.on_event("startup")
def _on_startup() -> None:
    """Ensure SQLite tables and materialized summaries exist on boot."""
    init_db()
    with db_session() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM slice_stats").fetchone()[0]
        icnt = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        if icnt > 0 and cnt == 0:
            recompute_all_analytics(conn)


@app.get("/")
def serve_index() -> FileResponse:
    """Serve single-page dark dashboard."""
    index_path = Path(STATIC_DIR) / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Dashboard UI not found")
    return FileResponse(index_path)


@app.get("/favicon.ico")
def serve_favicon() -> Response:
    """Serve clean inline SVG icon so browsers never log a /favicon.ico 404."""
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
        "<rect width='64' height='64' rx='14' fill='#0e0f12' stroke='#6fd8e8' stroke-width='3'/>"
        "<text x='50%' y='54%' dominant-baseline='middle' text-anchor='middle' "
        "fill='#6fd8e8' font-family='sans-serif' font-weight='800' font-size='34'>V</text>"
        "</svg>"
    )
    return Response(content=svg, media_type="image/svg+xml")


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/api/meta")
def api_meta() -> dict[str, Any]:
    """Return cluster countries, category groups, buckets, FX rates, and collector state."""
    init_db()
    now = int(time.time())
    with db_session() as conn:
        fx = get_fx_map(conn)
        backoff_until = int(get_state(conn, "backoff_until", "0") or "0")
        last_run = conn.execute("SELECT * FROM scrape_runs ORDER BY run_id DESC LIMIT 1").fetchone()
    buckets = [
        {"slug": t.bucket_slug, "label": t.bucket_label, "root_group": t.root_group, "catalog_id": t.catalog_id}
        for t in SWEEP_TARGETS
        if t.bucket_slug != "all"
    ]
    return {
        "cluster_countries": PL_CLUSTER_COUNTRIES,
        "root_groups": ROOT_GROUP_LABELS,
        "buckets": buckets,
        "fx_rates": fx,
        "collect_running": _collect_running,
        "backoff_remaining_sec": max(0, backoff_until - now),
        "last_run": dict(last_run) if last_run else None,
    }


@app.get("/api/overview")
def api_overview() -> dict[str, Any]:
    """Return cluster-wide totals, country coverage, top brands, and category breakdown."""
    init_db()
    with db_session() as conn:
        overview = get_overview_stats(conn)
        top_brands = query_rating_grid(conn, country_scope="ALL", root_group="all", bucket_slug="all", sort="volume", limit=30)
        hot_brands = query_rating_grid(conn, country_scope="ALL", root_group="all", bucket_slug="all", sort="fav_per_h", limit=12)
        recent_runs = [
            dict(r) for r in conn.execute("SELECT * FROM scrape_runs ORDER BY run_id DESC LIMIT 8").fetchall()
        ]
    return {
        **overview,
        "top_brands": top_brands,
        "hot_brands": hot_brands,
        "recent_runs": recent_runs,
        "collect_running": _collect_running,
    }


@app.get("/api/grid")
def api_grid(
    country: str = Query("ALL"),
    group: str = Query("all"),
    bucket: str = Query("all"),
    q: str = Query(""),
    sort: str = Query("score"),
    limit: int = Query(120, ge=1, le=500),
) -> dict[str, Any]:
    """Return materialized slice rows for Rating view."""
    init_db()
    with db_session() as conn:
        rows = query_rating_grid(
            conn,
            country_scope=country.upper() if country != "ALL" else "ALL",
            root_group=group,
            bucket_slug=bucket,
            search=q,
            sort=sort,
            limit=limit,
        )
    return {"items": rows, "count": len(rows)}


@app.get("/api/feed/{kind}")
def api_feed(
    kind: str,
    country: str = Query("ALL"),
    group: str = Query("all"),
    bucket: str = Query("all"),
    brand: str = Query(""),
    cut_only: bool = Query(False),
    min_price: float | None = Query(None),
    max_price: float | None = Query(None),
    limit: int = Query(90, ge=1, le=300),
) -> dict[str, Any]:
    """Return live item feeds: `fast` (sold), `hot` (demand), or `reco` (deals)."""
    if kind not in ("fast", "hot", "reco"):
        raise HTTPException(status_code=400, detail="Unsupported feed kind")
    init_db()
    with db_session() as conn:
        rows = query_feed(
            conn,
            kind=kind,
            country_scope=country.upper() if country != "ALL" else "ALL",
            root_group=group,
            bucket_slug=bucket,
            brand=brand,
            cut_only=cut_only,
            min_price=min_price,
            max_price=max_price,
            limit=limit,
        )
    return {"kind": kind, "items": rows, "count": len(rows)}


@app.get("/api/spread")
def api_spread(
    group: str = Query("all"),
    bucket: str = Query("all"),
    q: str = Query(""),
    limit: int = Query(80, ge=1, le=300),
) -> dict[str, Any]:
    """Return cross-country arbitrage gaps within the 13-country PL cluster."""
    init_db()
    with db_session() as conn:
        fx = get_fx_map(conn)
        where = ["1=1"]
        params: list[Any] = []
        if group != "all":
            where.append("root_group = ?")
            params.append(group)
        if bucket != "all":
            where.append("bucket_slug = ?")
            params.append(bucket)
        if q.strip():
            where.append("LOWER(brand) LIKE ?")
            params.append(f"%{q.strip().lower()}%")
        rows = conn.execute(
            f"""
            SELECT * FROM spread_stats
            WHERE {' AND '.join(where)}
            ORDER BY gap_pct DESC, (cheap_sample + expensive_sample) DESC
            LIMIT ?
            """,
            (*params, limit),
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["cheap_median_eur"] = pln_to_eur(d["cheap_median_pln"], fx)
        d["expensive_median_eur"] = pln_to_eur(d["expensive_median_pln"], fx)
        d["country_breakdown"] = json.loads(d.pop("country_breakdown_json", "{}"))
        items.append(d)
    return {"items": items, "count": len(items)}


@app.get("/api/slice")
def api_slice_detail(
    brand: str = Query(...),
    country: str = Query("ALL"),
    group: str = Query("all"),
    bucket: str = Query("all"),
) -> dict[str, Any]:
    """Return modal drilldown metrics, country breakdown, and sample items for a slice."""
    init_db()
    with db_session() as conn:
        return query_slice_detail(
            conn,
            country_scope=country.upper() if country != "ALL" else "ALL",
            root_group=group,
            bucket_slug=bucket,
            brand=brand,
        )


@app.post("/api/collect")
def api_trigger_collect(mode: str = Query("quick")) -> dict[str, Any]:
    """Trigger a single background collection run cleanly without blocking HTTP threads."""
    global _collect_running
    if mode not in ("quick", "full"):
        raise HTTPException(status_code=400, detail="mode must be 'quick' or 'full'")

    with _collect_lock:
        if _collect_running:
            return {"started": False, "message": "Сбор уже запущен в фоне"}
        _collect_running = True

    def _runner() -> None:
        global _collect_running
        try:
            run_collection(mode=mode)
        finally:
            with _collect_lock:
                _collect_running = False

    threading.Thread(target=_runner, daemon=True, name="vinted-collect-worker").start()
    return {"started": True, "mode": mode}
