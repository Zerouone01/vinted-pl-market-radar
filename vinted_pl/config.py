"""Configuration constants, Polish-cluster definitions, and category mappings."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
STATIC_DIR = Path(__file__).resolve().parent / "static"
DB_PATH = Path(os.environ.get("VINTED_PL_DB_PATH", str(DATA_DIR / "vinted_pl.db")))

SERVER_HOST = "127.0.0.1"
SERVER_PORT = int(os.environ.get("VINTED_PL_PORT", "8765"))

VINTED_BASE_URL = "https://www.vinted.pl"
DEFAULT_LOCALE_HEADER = "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7"

# Polite crawling limits & anti-block backoff (hours)
MIN_REQUEST_DELAY_SEC = 1.8
MAX_REQUEST_DELAY_SEC = 3.8
BACKOFF_HOURS_ON_BLOCK = 4.0

# Recheck intervals (in hours from first_seen_at) matching 3h -> 12h -> 24h -> 48h -> 72h -> 7d
RECHECK_SCHEDULE_HOURS: tuple[float, ...] = (3.0, 12.0, 24.0, 48.0, 72.0, 168.0)

# Thresholds for analytical reliability
SEEN_72H_THRESHOLD_HOURS = 72.0
RECENT_SOLD_WINDOW_DAYS = 3
PRIOR_SOLD_WINDOW_DAYS = 7
MIN_SLICE_ITEMS_RATING = 3
MIN_SPREAD_COUNTRY_ITEMS = 2
SNIPER_PRICE_RATIO = 0.65
SNIPER_MIN_SLICE_SOLD = 2
SNIPER_MIN_SELL_THROUGH = 0.30

# Polish Vinted delivery cluster (13 countries accessible on vinted.pl)
PL_CLUSTER_COUNTRIES: dict[str, dict[str, str]] = {
    "PL": {"name": "Польша", "flag": "🇵🇱", "currency": "PLN"},
    "CZ": {"name": "Чехия", "flag": "🇨🇿", "currency": "CZK"},
    "SK": {"name": "Словакия", "flag": "🇸🇰", "currency": "EUR"},
    "SE": {"name": "Швеция", "flag": "🇸🇪", "currency": "SEK"},
    "DK": {"name": "Дания", "flag": "🇩🇰", "currency": "DKK"},
    "FI": {"name": "Финляндия", "flag": "🇫🇮", "currency": "EUR"},
    "HU": {"name": "Венгрия", "flag": "🇭🇺", "currency": "HUF"},
    "RO": {"name": "Румыния", "flag": "🇷🇴", "currency": "RON"},
    "LT": {"name": "Литва", "flag": "🇱🇹", "currency": "EUR"},
    "LV": {"name": "Латвия", "flag": "🇱🇻", "currency": "EUR"},
    "EE": {"name": "Эстония", "flag": "🇪🇪", "currency": "EUR"},
    "HR": {"name": "Хорватия", "flag": "🇭🇷", "currency": "EUR"},
    "SI": {"name": "Словения", "flag": "🇸🇮", "currency": "EUR"},
}

TRACKED_CURRENCIES: tuple[str, ...] = ("PLN", "EUR", "CZK", "SEK", "DKK", "HUF", "RON")


@dataclass(frozen=True)
class SweepTarget:
    """Definition of a catalog bucket scanned during discovery sweeps."""

    catalog_id: int
    root_group: str
    bucket_slug: str
    bucket_label: str
    pages: int = 1


# Semantic category buckets aligned with Vinted PL taxonomy & Vendly structure
SWEEP_TARGETS: tuple[SweepTarget, ...] = (
    # General unbiased cluster flow (catalog_id=0 means /catalog without catalog[])
    SweepTarget(0, "all", "all", "Весь поток кластера", pages=3),
    # Men
    SweepTarget(79, "men", "hoodies", "Кофты и худи (М)", pages=2),
    SweepTarget(1206, "men", "jackets", "Куртки и верхняя (М)", pages=2),
    SweepTarget(76, "men", "tees", "Футболки и рубашки (М)", pages=1),
    SweepTarget(34, "men", "trousers", "Штаны (М)", pages=1),
    SweepTarget(257, "men", "jeans", "Джинсы (М)", pages=1),
    SweepTarget(1231, "men", "shoes", "Обувь (М)", pages=2),
    SweepTarget(80, "men", "shorts", "Шорты (М)", pages=1),
    SweepTarget(30, "sport", "sport_men", "Спорт (М)", pages=1),
    # Women
    SweepTarget(13, "women", "hoodies", "Кофты и свитера (Ж)", pages=2),
    SweepTarget(1037, "women", "jackets", "Куртки и пальто (Ж)", pages=2),
    SweepTarget(12, "women", "tees", "Топы и блузы (Ж)", pages=1),
    SweepTarget(10, "women", "dresses", "Платья (Ж)", pages=1),
    SweepTarget(9, "women", "trousers", "Штаны и леггинсы (Ж)", pages=1),
    SweepTarget(183, "women", "jeans", "Джинсы (Ж)", pages=1),
    SweepTarget(16, "women", "shoes", "Обувь (Ж)", pages=2),
    SweepTarget(19, "women", "bags", "Сумки и рюкзаки", pages=1),
    SweepTarget(73, "sport", "sport_women", "Спорт (Ж)", pages=1),
    # Kids
    SweepTarget(1193, "kids", "kids_all", "Детское", pages=1),
)

# High-liquidity brands on the PL cluster for targeted rotation sweeps
TOP_BRAND_TARGETS: tuple[tuple[int, str], ...] = (
    (53, "Nike"),
    (14, "adidas"),
    (12, "Zara"),
    (2319, "The North Face"),
    (88, "Ralph Lauren"),
    (362, "Carhartt"),
    (94, "Tommy Hilfiger"),
    (10, "Levi's"),
    (55, "New Balance"),
    (15, "Vans"),
    (14969, "Stone Island"),
    (5726, "Arc'teryx"),
    (364, "Patagonia"),
    (506, "Salomon"),
    (441, "Asics"),
    (54, "Puma"),
    (47, "Converse"),
    (1775, "Stüssy"),
    (304, "Diesel"),
    (102, "Lacoste"),
)

ROOT_GROUP_LABELS: dict[str, str] = {
    "all": "Все категории",
    "men": "Мужское",
    "women": "Женское",
    "kids": "Детское",
    "sport": "Спорт",
    "accessories": "Аксессуары",
    "other": "Прочее",
}
