"""Pure HTML/Next.js Flight parsers for Vinted PL pages."""

from __future__ import annotations

import json
import re
from typing import Any

from bs4 import BeautifulSoup

CAPTCHA_MARKERS: tuple[str, ...] = (
    "geo.captcha-delivery.com",
    "captcha-delivery.com",
    "datadome",
    "cf-turnstile",
    "challenge-platform",
    "/cdn-cgi/challenge-platform",
)

NEXT_F_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,(".*?")\]\)', re.DOTALL)
AGE_NUMBER_RE = re.compile(r"(\d+)")


class BlockedByProtectionError(RuntimeError):
    """Raised cleanly when Vinted serves a 403/429 or bot challenge page."""


def assert_not_blocked(status_code: int, body: str, url: str = "") -> None:
    """Abort immediately on rate-limit, forbidden status, or CAPTCHA challenge walls."""
    if status_code in (403, 429):
        raise BlockedByProtectionError(f"HTTP {status_code} on {url}")
    low = body[:12000].lower()
    # Check full body only for explicit DataDome / challenge domain URLs
    if any(marker in low for marker in CAPTCHA_MARKERS) or "geo.captcha-delivery.com" in body:
        raise BlockedByProtectionError(f"Anti-bot challenge detected on {url}")


def extract_flight_stream(html: str) -> str:
    """Extract concatenated Next.js App Router Flight payload from HTML or RSC response."""
    if "self.__next_f.push" not in html:
        return html
    parts: list[str] = []
    for raw_literal in NEXT_F_PUSH_RE.findall(html):
        try:
            decoded = json.loads(raw_literal)
            if isinstance(decoded, str):
                parts.append(decoded)
        except json.JSONDecodeError:
            continue
    return "".join(parts)


def _decode_json_after(text: str, marker: str, offset_from_marker: int = 0) -> Any | None:
    """Decode the first JSON value starting after `marker` inside `text`."""
    pos = text.find(marker)
    if pos == -1:
        return None
    start = pos + len(marker) - offset_from_marker
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(text, start)
        return obj
    except json.JSONDecodeError:
        return None


def _split_second_line(second_line: str | None) -> tuple[str | None, str | None]:
    """Parse Vinted's `XL · Very good` string into `(size, condition)`."""
    if not second_line:
        return None, None
    parts = [p.strip() for p in re.split(r"\s*[·•]\s*", second_line) if p.strip()]
    if len(parts) >= 2:
        return parts[0], parts[1]
    if len(parts) == 1:
        token = parts[0]
        # Condition words typically appear when size is omitted (e.g. bags/accessories)
        cond_hints = ("new", "good", "very good", "satisfactory", "nowy", "bardzo dobry", "dobry", "zadowalający")
        if any(h in token.lower() for h in cond_hints):
            return None, token
        return token, None
    return None, None


def _map_root_group(root_title: str) -> str:
    """Map Vinted PL top-level taxonomy title to normalized root_group."""
    low = root_title.lower()
    if "mężczy" in low or "men" in low:
        return "men"
    if "kobiet" in low or "women" in low:
        return "women"
    if "dziec" in low or "kid" in low:
        return "kids"
    return "other"


def _flatten_catalog_tree(nodes: list[dict[str, Any]], root_id: int | None = None, root_group: str = "other", parent_id: int | None = None, depth: int = 0) -> list[dict[str, Any]]:
    """Flatten nested Vinted `catalogTree` nodes into tabular records."""
    rows: list[dict[str, Any]] = []
    for node in nodes:
        cid = node.get("id")
        if cid is None:
            continue
        cid_int = int(cid)
        title = str(node.get("title") or "").strip()
        cur_root_id = root_id if root_id is not None else cid_int
        cur_group = root_group if depth > 0 else _map_root_group(title)
        if "sport" in title.lower():
            cur_group = "sport"
        rows.append(
            {
                "catalog_id": cid_int,
                "parent_id": parent_id,
                "root_id": cur_root_id,
                "root_group": cur_group,
                "title": title,
                "url": str(node.get("url") or ""),
                "depth": depth,
            }
        )
        children = node.get("catalogs") or []
        if isinstance(children, list) and children:
            rows.extend(_flatten_catalog_tree(children, cur_root_id, cur_group, cid_int, depth + 1))
    return rows


def parse_catalog_payload(html_or_rsc: str) -> dict[str, Any]:
    """Parse catalog items, pagination, and taxonomy tree from a Vinted /catalog page."""
    flight = extract_flight_stream(html_or_rsc)
    items_block = _decode_json_after(flight, '"items":{"items":[', offset_from_marker=len('{"items":['))
    if not isinstance(items_block, dict):
        items_block = _decode_json_after(flight, '"items":', offset_from_marker=0)

    catalog_tree = _decode_json_after(flight, '"catalogTree":[', offset_from_marker=1)
    flat_catalogs = _flatten_catalog_tree(catalog_tree) if isinstance(catalog_tree, list) else []

    parsed_items: list[dict[str, Any]] = []
    pagination: dict[str, Any] = {}
    if isinstance(items_block, dict):
        pagination = items_block.get("pagination") or {}
        for entry in items_block.get("items") or []:
            prod = entry.get("productItem") if isinstance(entry, dict) else None
            if not isinstance(prod, dict):
                continue
            item_id = prod.get("id") or entry.get("id")
            if not item_id:
                continue
            price_obj = prod.get("price") or {}
            total_obj = prod.get("totalItemPrice") or {}
            box = prod.get("itemBox") or {}
            user = prod.get("user") or {}

            brand_raw = str(box.get("firstLine") or "").strip()
            brand = brand_raw if brand_raw else "Без бренда"
            size, condition = _split_second_line(box.get("secondLine"))
            try:
                price_amount = float(price_obj.get("amount", 0.0))
            except (TypeError, ValueError):
                continue
            if price_amount <= 0:
                continue
            try:
                total_amount = float(total_obj.get("amount", price_amount))
            except (TypeError, ValueError):
                total_amount = price_amount

            parsed_items.append(
                {
                    "item_id": int(item_id),
                    "title": str(prod.get("title") or "").strip() or f"Item {item_id}",
                    "url": str(prod.get("url") or f"/items/{item_id}"),
                    "brand": brand,
                    "size": size,
                    "condition": condition,
                    "price_amount": price_amount,
                    "total_amount": total_amount,
                    "currency_code": str(price_obj.get("currencyCode") or "PLN").upper(),
                    "favourite_count": int(prod.get("favouriteCount") or 0),
                    "is_promoted": 1 if prod.get("isPromoted") else 0,
                    "thumbnail_url": str(prod.get("thumbnailUrl") or ""),
                    "seller_id": int(user["id"]) if user.get("id") else None,
                    "is_business": 1 if user.get("isBusiness") else 0,
                }
            )

    return {
        "items": parsed_items,
        "pagination": pagination,
        "catalogs": flat_catalogs,
    }


def parse_relative_age_hours(uploaded_hint: str | None) -> float | None:
    """Convert Vinted relative age label ('3 hours ago', '2 dni temu') into hours."""
    if not uploaded_hint:
        return None
    low = uploaded_hint.lower().strip()
    if any(tok in low for tok in ("just now", "teraz", "chwilą", "sekund", "second")):
        return 0.05
    if any(tok in low for tok in ("wczoraj", "yesterday")):
        return 24.0
    m = AGE_NUMBER_RE.search(low)
    num = float(m.group(1)) if m else 1.0
    if any(tok in low for tok in ("minut", "min")):
        return round(num / 60.0, 2)
    if any(tok in low for tok in ("hour", "godz")):
        return round(num, 2)
    if any(tok in low for tok in ("day", "dni", "dzień")):
        return round(num * 24.0, 2)
    if any(tok in low for tok in ("week", "tydz", "tygod")):
        return round(num * 168.0, 2)
    if any(tok in low for tok in ("month", "mies")):
        return round(num * 720.0, 2)
    return None


def parse_item_detail(html: str, status_code: int, item_id: int, final_url: str = "") -> dict[str, Any]:
    """Classify item status (`active`, `reserved`, `confirmed_sold`, `vanished`) and extract details."""
    if status_code in (404, 410):
        return {"item_id": item_id, "status": "vanished", "reason": f"http_{status_code}"}
    if final_url and f"/{item_id}" not in final_url and "/items/" not in final_url:
        return {"item_id": item_id, "status": "vanished", "reason": "redirect_away"}

    flight = extract_flight_stream(html)
    item_dto = _decode_json_after(flight, '"item":{"brand_dto"', offset_from_marker=len('{"brand_dto"'))
    if not isinstance(item_dto, dict):
        item_dto = _decode_json_after(flight, '"item":{', offset_from_marker=1)

    if not isinstance(item_dto, dict) and '"isClosed"' not in flight and '"is_closed"' not in flight:
        return {"item_id": item_id, "status": "vanished", "reason": "missing_item_payload"}

    # Strict distinction between confirmed_sold, reserved, hidden/vanished, and active
    is_closed = (
        bool(item_dto.get("is_closed")) if isinstance(item_dto, dict) and "is_closed" in item_dto else False
    ) or ('"isClosed":true' in flight) or ('"is_closed":true' in flight)
    is_reserved = (
        bool(item_dto.get("is_reserved")) if isinstance(item_dto, dict) and "is_reserved" in item_dto else False
    ) or ('"is_reserved":true' in flight)
    is_hidden = (
        bool(item_dto.get("is_hidden")) if isinstance(item_dto, dict) and "is_hidden" in item_dto else False
    ) or ('"is_hidden":true' in flight)
    can_buy = item_dto.get("can_buy") if isinstance(item_dto, dict) else None

    sold_badge = bool(
        re.search(r'data-testid="item-status--sold"|"is_sold":true|"sold":true', flight)
    )

    if is_closed or sold_badge:
        status = "confirmed_sold"
    elif is_reserved:
        status = "reserved"
    elif is_hidden or can_buy is False:
        # Hidden or deactivated without explicit sold/closed signal is NOT counted as a sale
        status = "vanished"
    else:
        status = "active"

    # Parse plugins for favourite_count & upload_date & attributes
    favourite_count: int | None = None
    m_fav = re.search(r'"favourite_count":(\d+)', flight)
    if m_fav:
        favourite_count = int(m_fav.group(1))
    else:
        soup = BeautifulSoup(html, "lxml")
        fav_btn = soup.select_one('[data-testid="favourite-button"]')
        if fav_btn:
            digits = re.sub(r"\D+", "", fav_btn.get_text(strip=True))
            if digits:
                favourite_count = int(digits)

    uploaded_hint: str | None = None
    m_up = re.search(r'"code":"upload_date","data":\{[^}]*"value":"([^"]+)"', flight)
    if m_up:
        uploaded_hint = m_up.group(1)

    catalog_id: int | None = None
    brand: str | None = None
    brand_id: int | None = None
    price_amount: float | None = None
    currency_code: str | None = None
    seller_id: int | None = None

    if isinstance(item_dto, dict):
        if item_dto.get("catalog_id") is not None:
            try:
                catalog_id = int(item_dto["catalog_id"])
            except (TypeError, ValueError):
                pass
        bdto = item_dto.get("brand_dto")
        if isinstance(bdto, dict):
            if bdto.get("title"):
                brand = str(bdto["title"]).strip()
            if bdto.get("id"):
                try:
                    brand_id = int(bdto["id"])
                except (TypeError, ValueError):
                    pass
        p_obj = item_dto.get("price")
        if isinstance(p_obj, dict) and p_obj.get("amount") is not None:
            try:
                price_amount = float(p_obj["amount"])
                currency_code = str(p_obj.get("currency_code") or item_dto.get("currency") or "PLN").upper()
            except (TypeError, ValueError):
                pass
        if item_dto.get("seller_id") is not None:
            try:
                seller_id = int(item_dto["seller_id"])
            except (TypeError, ValueError):
                pass

    return {
        "item_id": item_id,
        "status": status,
        "catalog_id": catalog_id,
        "brand": brand,
        "brand_id": brand_id,
        "favourite_count": favourite_count,
        "price_amount": price_amount,
        "currency_code": currency_code,
        "seller_id": seller_id,
        "uploaded_hint": uploaded_hint,
        "age_hours_hint": parse_relative_age_hours(uploaded_hint),
    }


def parse_member_profile(html: str, seller_id: int) -> dict[str, Any] | None:
    """Extract seller country, city, currency, and reputation from /member/{id}."""
    flight = extract_flight_stream(html)
    # Locate the rich user object containing country_iso_code
    m = re.search(r'"user":\{[^}]*"country_iso_code":"([A-Z]{2})"', flight)
    user_obj: dict[str, Any] | None = None
    if m:
        start = flight.rfind('{"', 0, m.start() + 10)
        # Try decoding specifically from '"user":{'
        pos_user = flight.rfind('"user":{', 0, m.end())
        if pos_user != -1:
            decoder = json.JSONDecoder()
            try:
                user_obj, _ = decoder.raw_decode(flight, pos_user + len('"user":'))
            except json.JSONDecodeError:
                user_obj = None

    if not isinstance(user_obj, dict):
        # Regex fallback directly across flight text
        c_iso = re.search(r'"country_iso_code":"([A-Z]{2})"', flight)
        if not c_iso:
            return None
        city_m = re.search(r'"city":"([^"]*)"', flight)
        curr_m = re.search(r'"currency":"([A-Z]{3})"', flight)
        login_m = re.search(r'"login":"([^"]+)"', flight)
        return {
            "seller_id": seller_id,
            "login": login_m.group(1) if login_m else None,
            "country_code": c_iso.group(1),
            "country_title": None,
            "city": city_m.group(1) if city_m else None,
            "native_currency": curr_m.group(1) if curr_m else None,
            "item_count": None,
            "taken_item_count": None,
            "feedback_count": None,
            "feedback_reputation": None,
            "is_business": 0,
            "profile_url": f"https://www.vinted.pl/member/{seller_id}",
        }

    return {
        "seller_id": seller_id,
        "login": user_obj.get("login"),
        "country_code": str(user_obj.get("country_iso_code") or "??").upper(),
        "country_title": user_obj.get("country_title"),
        "city": user_obj.get("city"),
        "native_currency": str(user_obj.get("currency") or "").upper() or None,
        "item_count": user_obj.get("item_count"),
        "taken_item_count": user_obj.get("taken_item_count"),
        "feedback_count": user_obj.get("feedback_count"),
        "feedback_reputation": user_obj.get("feedback_reputation"),
        "is_business": 1 if user_obj.get("is_business") else 0,
        "profile_url": str(user_obj.get("profile_url") or f"https://www.vinted.pl/member/{seller_id}"),
    }
