"""CLI entrypoint for collecting Vinted PL data, recomputing metrics, and serving dashboard."""

from __future__ import annotations

import argparse
import json
import logging
import sys

import uvicorn

from vinted_pl.analytics import get_overview_stats, recompute_all_analytics
from vinted_pl.config import SERVER_HOST, SERVER_PORT
from vinted_pl.collector import run_collection
from vinted_pl.db import db_session, init_db


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def main(argv: list[str] | None = None) -> int:
    """Parse CLI command (`init`, `collect`, `recompute`, `serve`, `stats`) and execute."""
    parser = argparse.ArgumentParser(description="Local Vinted PL-cluster analytics CLI")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize SQLite schema")

    p_col = sub.add_parser("collect", help="Run a polite live scrape + analytics cycle")
    p_col.add_argument("--mode", choices=["quick", "full"], default="full")
    p_col.add_argument("--ignore-backoff", action="store_true")

    sub.add_parser("recompute", help="Recompute materialized slice & spread stats")
    sub.add_parser("stats", help="Print JSON summary of DB totals and recent runs")

    p_srv = sub.add_parser("serve", help="Start local FastAPI dashboard on 127.0.0.1")
    p_srv.add_argument("--host", default=SERVER_HOST)
    p_srv.add_argument("--port", type=int, default=SERVER_PORT)

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    if args.cmd == "init":
        db_path = init_db()
        print(f"Initialized SQLite DB at {db_path}")
        return 0

    if args.cmd == "collect":
        res = run_collection(mode=args.mode, ignore_backoff=args.ignore_backoff)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("status") in ("ok", "cooldown") else 1

    if args.cmd == "recompute":
        init_db()
        with db_session() as conn:
            res = recompute_all_analytics(conn)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "stats":
        init_db()
        with db_session() as conn:
            res = get_overview_stats(conn)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "serve":
        # Force loopback-only binding unless overridden locally
        init_db()
        uvicorn.run("vinted_pl.api:app", host=args.host, port=args.port, log_level="info")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
