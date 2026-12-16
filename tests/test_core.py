"""Unit tests for parser, confirmed_sold vs vanished isolation, cohort math, and FastAPI routes."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from vinted_pl.analytics import compute_price_band, query_feed, query_rating_grid, recompute_all_analytics
from vinted_pl.api import app
from vinted_pl.db import db_session, init_db
from vinted_pl.parser import (
    BlockedByProtectionError,
    assert_not_blocked,
    parse_catalog_payload,
    parse_item_detail,
    parse_member_profile,
    parse_relative_age_hours,
)


def _wrap_flight(payload_text: str) -> str:
    return f'<html><body><script>self.__next_f.push([1,{json.dumps(payload_text)}])</script></body></html>'


class TestVintedCore(unittest.TestCase):
    def test_block_detection_never_silent(self) -> None:
        with self.assertRaises(BlockedByProtectionError):
            assert_not_blocked(403, "Forbidden", "https://www.vinted.pl/")
        with self.assertRaises(BlockedByProtectionError):
            assert_not_blocked(200, '<script src="https://geo.captcha-delivery.com/captcha/"></script>', "https://www.vinted.pl/")

    def test_catalog_flight_parser(self) -> None:
        sample_flight = '1a:["$","div",null,{"items":{"items":[{"id":123,"productItem":{"id":123,"title":"Carhartt Detroit Jacket","url":"/items/123-carhartt","favouriteCount":14,"price":{"amount":"220.00","currencyCode":"PLN"},"totalItemPrice":{"amount":"235.00","currencyCode":"PLN"},"isPromoted":false,"thumbnailUrl":"https://img/1.webp","user":{"id":999,"isBusiness":false},"itemBox":{"firstLine":"Carhartt","secondLine":"L · Very good"}}}],"pagination":{"current_page":1,"total_pages":1}}}]'
        parsed = parse_catalog_payload(_wrap_flight(sample_flight))
        self.assertEqual(len(parsed["items"]), 1)
        item = parsed["items"][0]
        self.assertEqual(item["item_id"], 123)
        self.assertEqual(item["brand"], "Carhartt")
        self.assertEqual(item["size"], "L")
        self.assertEqual(item["condition"], "Very good")
        self.assertEqual(item["price_amount"], 220.0)
        self.assertEqual(item["favourite_count"], 14)

    def test_sold_vs_vanished_strict(self) -> None:
        # 404 is strictly vanished
        van = parse_item_detail("Not found", 404, 555)
        self.assertEqual(van["status"], "vanished")

        # is_hidden or can_buy=False without closed/sold flag -> vanished (never sold)
        hidden_html = _wrap_flight('{"item":{"brand_dto":{"id":"1","title":"Nike"},"catalog_id":"79","can_buy":false,"is_hidden":true,"is_reserved":false,"price":{"amount":"100","currency_code":"PLN"}}}')
        self.assertEqual(parse_item_detail(hidden_html, 200, 556)["status"], "vanished")

        # isClosed:true -> confirmed_sold
        sold_html = _wrap_flight('{"item":{"brand_dto":{"id":"1","title":"Nike"},"catalog_id":"79","can_buy":false,"is_closed":true,"is_hidden":false,"is_reserved":false,"price":{"amount":"100","currency_code":"PLN"}},"favourite_count":9,"isClosed":true}')
        sold = parse_item_detail(sold_html, 200, 557)
        self.assertEqual(sold["status"], "confirmed_sold")
        self.assertEqual(sold["favourite_count"], 9)

    def test_member_profile_country(self) -> None:
        mhtml = _wrap_flight('{"user":{"id":777,"login":"nord_shop","country_iso_code":"SE","country_title":"Sweden","city":"Stockholm","currency":"SEK","item_count":12,"taken_item_count":45,"feedback_count":40,"feedback_reputation":1.0,"is_business":false,"profile_url":"https://www.vinted.pl/member/777"}}')
        prof = parse_member_profile(mhtml, 777)
        self.assertIsNotNone(prof)
        self.assertEqual(prof["country_code"], "SE")
        self.assertEqual(prof["native_currency"], "SEK")
        self.assertEqual(prof["city"], "Stockholm")

    def test_relative_age_hours(self) -> None:
        self.assertEqual(parse_relative_age_hours("3 hours ago"), 3.0)
        self.assertEqual(parse_relative_age_hours("2 dni temu"), 48.0)

    def test_analytics_cohort_vanished_exclusion_and_spread(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "test.db"
            init_db(db_file)
            now = int(time.time())
            h90 = now - 90 * 3600
            h80 = now - 80 * 3600
            h10 = now - 10 * 3600

            with db_session(db_file) as conn:
                # 4 matured items (>=72h), 1 confirmed_sold within 48h, 1 vanished (excluded), 2 still active -> pct_3d = 1/3 = 33.3%
                rows = [
                    # CZ cheap Carhartt
                    (1, "/items/1", "J1", "Carhartt", "men", "jackets", "Куртки (М)", "CZ", 180.0, 200.0, 12, "confirmed_sold", h90, h90 + 24 * 3600, h90 + 24 * 3600),
                    (2, "/items/2", "J2", "Carhartt", "men", "jackets", "Куртки (М)", "CZ", 200.0, 200.0, 8, "active", h90, now, None),
                    (3, "/items/3", "J3", "Carhartt", "men", "jackets", "Куртки (М)", "CZ", 190.0, 190.0, 1, "vanished", h80, h80 + 20 * 3600, None),
                    # SE more expensive Carhartt
                    (4, "/items/4", "J4", "Carhartt", "men", "jackets", "Куртки (М)", "SE", 320.0, 320.0, 5, "active", h80, now, None),
                    (5, "/items/5", "J5", "Carhartt", "men", "jackets", "Куртки (М)", "SE", 340.0, 340.0, 9, "active", h10, now, None),
                    # Brand new cheap undervalued active item (reco candidate: 100 <= 0.72 * median)
                    (6, "/items/6", "J6", "Carhartt", "men", "jackets", "Куртки (М)", "CZ", 100.0, 100.0, 15, "active", h10, now, None),
                ]
                for iid, url, title, brand, rg, bs, bl, cc, p, fp, fav, st, fsa, lsa, sa in rows:
                    conn.execute(
                        """
                        INSERT INTO items (
                            item_id, url, title, brand, root_group, bucket_slug, bucket_label,
                            country_code, price_pln, first_price_pln, favourite_count, status,
                            first_seen_at, last_seen_at, sold_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (iid, url, title, brand, rg, bs, bl, cc, p, fp, fav, st, fsa, lsa, sa),
                    )

                summary = recompute_all_analytics(conn)
                self.assertGreaterEqual(summary["slices_written"], 1)
                self.assertGreaterEqual(summary["spreads_written"], 1)

                grid = query_rating_grid(conn, country_scope="ALL", root_group="men", bucket_slug="jackets")
                self.assertEqual(len(grid), 1)
                g = grid[0]
                # Vanished (item 3) MUST NOT count as sold or valid! Valid = 5 (1 sold, 4 active)
                self.assertEqual(g["sold_count"], 1)
                self.assertEqual(g["active_count"], 4)
                self.assertEqual(g["vanished_count"], 1)
                self.assertAlmostEqual(g["sell_through"], 0.2, places=2)
                # Matured >=72h non-vanished items: 1 (sold in 24h), 2 (active), 4 (active) -> 1/3 = 33.3%
                self.assertAlmostEqual(g["pct_3d"], 33.3, places=1)
                # Prices sorted: [100, 180, 200, 320, 340] -> median 200, Q25=180, Q75=320
                self.assertEqual(g["median_price_pln"], 200.0)
                self.assertEqual(g["popular_lo_pln"], 180.0)
                self.assertEqual(g["popular_hi_pln"], 320.0)

                spread = conn.execute("SELECT * FROM spread_stats WHERE root_group='men'").fetchone()
                self.assertEqual(spread["cheap_country"], "CZ")
                self.assertEqual(spread["expensive_country"], "SE")

                reco = query_feed(conn, kind="reco")
                self.assertTrue(any(r["item_id"] == 6 for r in reco))

    def test_fastapi_routes(self) -> None:
        client = TestClient(app)
        self.assertEqual(client.get("/").status_code, 200)
        self.assertEqual(client.get("/api/meta").status_code, 200)
        self.assertEqual(client.get("/api/overview").status_code, 200)
        self.assertEqual(client.get("/api/grid").status_code, 200)
        self.assertEqual(client.get("/api/feed/hot").status_code, 200)
        self.assertEqual(client.get("/api/spread").status_code, 200)
        self.assertEqual(client.get("/api/feed/invalid").status_code, 400)


if __name__ == "__main__":
    unittest.main()
