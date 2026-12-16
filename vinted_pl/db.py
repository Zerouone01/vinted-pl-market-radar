"""SQLite storage, WAL connection helper, and schema management."""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from vinted_pl.config import DB_PATH

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS catalogs (
    catalog_id INTEGER PRIMARY KEY,
    parent_id INTEGER,
    root_id INTEGER,
    root_group TEXT NOT NULL DEFAULT 'other',
    title TEXT NOT NULL,
    url TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sellers (
    seller_id INTEGER PRIMARY KEY,
    login TEXT,
    country_code TEXT,
    country_title TEXT,
    city TEXT,
    native_currency TEXT,
    item_count INTEGER,
    taken_item_count INTEGER,
    feedback_count INTEGER,
    feedback_reputation REAL,
    is_business INTEGER NOT NULL DEFAULT 0,
    profile_url TEXT,
    enriched_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    item_id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    brand TEXT NOT NULL DEFAULT 'Без бренда',
    brand_id INTEGER,
    catalog_id INTEGER,
    sweep_catalog_id INTEGER,
    root_group TEXT NOT NULL DEFAULT 'other',
    bucket_slug TEXT NOT NULL DEFAULT 'other',
    bucket_label TEXT NOT NULL DEFAULT 'Прочее',
    size TEXT,
    condition TEXT,
    seller_id INTEGER,
    country_code TEXT NOT NULL DEFAULT '??',
    price_pln REAL NOT NULL,
    first_price_pln REAL NOT NULL,
    total_price_pln REAL,
    currency_code TEXT NOT NULL DEFAULT 'PLN',
    price_cut_pln REAL NOT NULL DEFAULT 0.0,
    price_cut_pct REAL NOT NULL DEFAULT 0.0,
    favourite_count INTEGER NOT NULL DEFAULT 0,
    first_fav_count INTEGER NOT NULL DEFAULT 0,
    is_promoted INTEGER NOT NULL DEFAULT 0,
    is_business INTEGER NOT NULL DEFAULT 0,
    thumbnail_url TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    last_checked_at INTEGER,
    next_check_at INTEGER,
    recheck_stage INTEGER NOT NULL DEFAULT 0,
    sold_at INTEGER,
    vanished_at INTEGER,
    uploaded_hint TEXT
);

CREATE TABLE IF NOT EXISTS item_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    checked_at INTEGER NOT NULL,
    price_pln REAL NOT NULL,
    favourite_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    FOREIGN KEY(item_id) REFERENCES items(item_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS slice_stats (
    slice_key TEXT PRIMARY KEY,
    country_scope TEXT NOT NULL,
    root_group TEXT NOT NULL,
    bucket_slug TEXT NOT NULL,
    bucket_label TEXT NOT NULL,
    brand TEXT NOT NULL,
    active_count INTEGER NOT NULL,
    sold_count INTEGER NOT NULL,
    reserved_count INTEGER NOT NULL,
    vanished_count INTEGER NOT NULL,
    sell_through REAL NOT NULL,
    median_price_pln REAL,
    popular_lo_pln REAL,
    popular_hi_pln REAL,
    median_sold_hours REAL,
    cohort_72h_total INTEGER NOT NULL DEFAULT 0,
    cohort_72h_sold INTEGER NOT NULL DEFAULT 0,
    pct_3d REAL,
    avg_fav_per_h REAL NOT NULL DEFAULT 0.0,
    avg_observed_h REAL NOT NULL DEFAULT 0.0,
    trend_pct REAL,
    score REAL NOT NULL DEFAULT 0.0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS spread_stats (
    spread_key TEXT PRIMARY KEY,
    root_group TEXT NOT NULL,
    bucket_slug TEXT NOT NULL,
    bucket_label TEXT NOT NULL,
    brand TEXT NOT NULL,
    cheap_country TEXT NOT NULL,
    expensive_country TEXT NOT NULL,
    cheap_median_pln REAL NOT NULL,
    expensive_median_pln REAL NOT NULL,
    gap_pct REAL NOT NULL,
    cheap_sample INTEGER NOT NULL,
    expensive_sample INTEGER NOT NULL,
    country_breakdown_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fx_rates (
    currency TEXT PRIMARY KEY,
    pln_per_unit REAL NOT NULL,
    units_per_pln REAL NOT NULL,
    source TEXT NOT NULL,
    source_date TEXT,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS scrape_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS scrape_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    requests_made INTEGER NOT NULL DEFAULT 0,
    items_seen INTEGER NOT NULL DEFAULT 0,
    items_new INTEGER NOT NULL DEFAULT 0,
    items_sold INTEGER NOT NULL DEFAULT 0,
    items_vanished INTEGER NOT NULL DEFAULT 0,
    sellers_enriched INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS alert_history (
    alert_key TEXT PRIMARY KEY,
    item_id INTEGER,
    kind TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_slice ON items(root_group, bucket_slug, brand);
CREATE INDEX IF NOT EXISTS idx_items_status_next ON items(status, next_check_at);
CREATE INDEX IF NOT EXISTS idx_items_brand ON items(brand);
CREATE INDEX IF NOT EXISTS idx_items_seller ON items(seller_id);
CREATE INDEX IF NOT EXISTS idx_items_country ON items(country_code);
CREATE INDEX IF NOT EXISTS idx_items_sold_at ON items(sold_at);
CREATE INDEX IF NOT EXISTS idx_snapshots_item ON item_snapshots(item_id, checked_at);
CREATE INDEX IF NOT EXISTS idx_slice_country_score ON slice_stats(country_scope, score DESC);
"""


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    """Create a SQLite connection configured with WAL mode and Row factory."""
    target = Path(db_path) if db_path is not None else DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Context manager yielding an initialized SQLite connection that commits cleanly."""
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> Path:
    """Initialize all tables and indices idempotently."""
    target = Path(db_path) if db_path is not None else DB_PATH
    with db_session(target) as conn:
        conn.executescript(SCHEMA_SQL)
        now = int(time.time())
        conn.execute(
            """
            INSERT OR IGNORE INTO fx_rates (currency, pln_per_unit, units_per_pln, source, source_date, updated_at)
            VALUES ('PLN', 1.0, 1.0, 'static', date('now'), ?)
            """,
            (now,),
        )
    return target


def get_state(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    """Read a key from the persistent scrape_state table."""
    row = conn.execute("SELECT value FROM scrape_state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Upsert a key into scrape_state."""
    now = int(time.time())
    conn.execute(
        """
        INSERT INTO scrape_state (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, now),
    )
