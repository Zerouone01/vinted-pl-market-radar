"""FX currency rates updater and PLN/EUR conversion helpers."""

from __future__ import annotations

import logging
import sqlite3
import time

import httpx

from vinted_pl.config import TRACKED_CURRENCIES

logger = logging.getLogger(__name__)

# Conservative fallback FX (1 unit -> PLN) used only before the first live FX sync
FALLBACK_PLN_PER_UNIT: dict[str, float] = {
    "PLN": 1.0,
    "EUR": 4.30,
    "CZK": 0.175,
    "SEK": 0.39,
    "DKK": 0.58,
    "HUF": 0.011,
    "RON": 0.86,
}

FRANKFURTER_URL = "https://api.frankfurter.app/latest?from=PLN&to=EUR,SEK,DKK,CZK,HUF,RON"
NBP_URL = "https://api.nbp.pl/api/exchangerates/tables/A/?format=json"


def refresh_fx_rates(conn: sqlite3.Connection, force: bool = False) -> dict[str, float]:
    """Fetch fresh FX rates into fx_rates table (max once per 12h unless forced).

    Returns a mapping `{currency: pln_per_unit}`.
    """
    now = int(time.time())
    if not force:
        row = conn.execute("SELECT MIN(updated_at) AS min_ts, COUNT(*) AS cnt FROM fx_rates WHERE currency != 'PLN'").fetchone()
        if row and row["cnt"] >= len(TRACKED_CURRENCIES) - 1 and row["min_ts"] and now - int(row["min_ts"]) < 43200:
            return get_fx_map(conn)

    source_name = ""
    source_date = ""

    # 1. Try NBP (Polish National Bank official mid-rates)
    try:
        resp = httpx.get(NBP_URL, timeout=12.0)
        if resp.status_code == 200:
            tables = resp.json()
            if tables and isinstance(tables, list):
                table = tables[0]
                source_date = str(table.get("effectiveDate", ""))
                source_name = "nbp.pl"
                parsed: dict[str, float] = {"PLN": 1.0}
                for entry in table.get("rates", []):
                    code = str(entry.get("code", "")).upper()
                    mid = float(entry.get("mid", 0.0))
                    if code in TRACKED_CURRENCIES and mid > 0:
                        # NBP quotes PLN per 1 unit directly
                        parsed[code] = mid
                if "EUR" in parsed:
                    _store_pln_per_unit_rates(conn, parsed, source_name, source_date, now)
                    return get_fx_map(conn)
    except Exception as exc:
        logger.warning("NBP FX fetch failed, falling back to Frankfurter: %s", exc)

    # 2. Fallback to Frankfurter ECB rates
    try:
        resp = httpx.get(FRANKFURTER_URL, timeout=12.0)
        if resp.status_code == 200:
            payload = resp.json()
            source_date = str(payload.get("date", ""))
            source_name = "frankfurter.app"
            raw_rates = payload.get("rates", {})
            parsed = {"PLN": 1.0}
            for code, units_per_pln in raw_rates.items():
                code_up = str(code).upper()
                val = float(units_per_pln)
                if code_up in TRACKED_CURRENCIES and val > 0:
                    parsed[code_up] = 1.0 / val
            if len(parsed) > 1:
                _store_pln_per_unit_rates(conn, parsed, source_name, source_date, now)
                return get_fx_map(conn)
    except Exception as exc:
        logger.warning("Frankfurter FX fetch failed: %s", exc)

    # 3. Seed static fallbacks if DB has nothing yet
    existing = get_fx_map(conn)
    if len(existing) < len(TRACKED_CURRENCIES):
        _store_pln_per_unit_rates(conn, FALLBACK_PLN_PER_UNIT, "fallback", "", now)
    return get_fx_map(conn)


def _store_pln_per_unit_rates(
    conn: sqlite3.Connection,
    pln_per_unit_map: dict[str, float],
    source: str,
    source_date: str,
    now: int,
) -> None:
    """Persist `{currency: pln_per_unit}` rates into SQLite."""
    for currency, pln_per_unit in pln_per_unit_map.items():
        if pln_per_unit <= 0:
            continue
        units_per_pln = 1.0 / pln_per_unit
        conn.execute(
            """
            INSERT INTO fx_rates (currency, pln_per_unit, units_per_pln, source, source_date, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(currency) DO UPDATE SET
                pln_per_unit = excluded.pln_per_unit,
                units_per_pln = excluded.units_per_pln,
                source = excluded.source,
                source_date = excluded.source_date,
                updated_at = excluded.updated_at
            """,
            (currency, pln_per_unit, units_per_pln, source, source_date, now),
        )


def get_fx_map(conn: sqlite3.Connection) -> dict[str, float]:
    """Return `{currency: pln_per_unit}` from DB merged with safe defaults."""
    out = dict(FALLBACK_PLN_PER_UNIT)
    rows = conn.execute("SELECT currency, pln_per_unit FROM fx_rates").fetchall()
    for r in rows:
        out[str(r["currency"])] = float(r["pln_per_unit"])
    return out


def to_pln(amount: float, currency: str, fx_map: dict[str, float]) -> float:
    """Convert any supported currency amount into PLN."""
    rate = fx_map.get(currency.upper(), 1.0)
    return round(amount * rate, 2)


def pln_to_eur(amount_pln: float | None, fx_map: dict[str, float]) -> float | None:
    """Convert a PLN amount into EUR using cached FX rate."""
    if amount_pln is None:
        return None
    eur_in_pln = fx_map.get("EUR", 4.30)
    return round(amount_pln / eur_in_pln, 2) if eur_in_pln > 0 else None
