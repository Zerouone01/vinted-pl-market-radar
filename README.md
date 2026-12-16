# Vinted PL Market Intelligence Radar

> **Near real-time e-commerce KPI dashboard, autonomous 40-minute collector & rule-based Telegram alert sniper covering the 13-country Polish Vinted cluster (`PL, CZ, SK, SE, DK, FI, HU, RO, LT, LV, EE, HR, SI`).**

Built from scratch in days using AI-first vibecoding as a 100% local, zero-subscription alternative to paid e-commerce intelligence SaaS platforms.

### Production Scale & Metrics
- **344,983+ active & tracked listings** across **53,653 unique brands** indexed in SQLite
- **13 European shipping markets** normalized into PLN via live FX rates (`fx.py`)
- **Automated 40-minute collection cycle** (`launchd`) saving ~110 hrs/year of manual market tracking
- **Anti-ban resilience:** automatic detection of HTTP 403/429 or DataDome challenges → clean abort, 4-hour exponential back-off, and instant Telegram operator alert

### Architecture
- `vinted_pl/collector.py` — Multi-catalog collector (`quick` & `full` modes) with snapshot history and sold-item verification
- `vinted_pl/analytics.py` — Real-time slice metrics: median prices, market spreads, sell-through rates, item velocity
- `vinted_pl/alerts.py` — Deduplicated rule-based **Telegram sniper** triggering alerts on steeply undervalued liquid listings
- `vinted_pl/api.py` + `vinted_pl/static/` — Local **real-time KPI web dashboard** & JSON REST API (`127.0.0.1:8765`)
- `vinted_pl/db.py` — SQLite schema with WAL mode and indexed snapshot tables
- `tests/` — Unit test suite (`unittest`) covering parser, analytics, and alert logic

### Quick Start
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
cp .env.example .env  # Optional: add TG_BOT_TOKEN & TG_CHAT_ID for Telegram alerts

# Run analytics tests
python -m unittest discover -s tests -v

# Start local KPI web dashboard
python -m vinted_pl.cli serve
```
