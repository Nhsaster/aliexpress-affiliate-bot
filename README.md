# AliExpress Affiliate Telegram Bot (Algeria Edition — USD Only)

Production-ready async Telegram bot built with **Python 3.12+**, **aiogram v3**, **httpx**, and **SQLite (`aiosqlite`)** using the official **AliExpress Affiliate Open Platform API** (`api-sg.aliexpress.com/sync`, HMAC-SHA256 signing).

Designed specifically for **Algerian buyers and deal channels** with **USD-only pricing** and trilingual support (**Arabic MSA**, **Algerian Darija**, and **French**).

---

## Key Features

- **Multi-Channel USD Price Breakdown**: Extracts prices from the official AliExpress API, `pdp_npi` URL metadata, exact-ID catalog matches, and optional enrichment — clearly displaying **Base**, **SuperDeals**, **Coins**, and **Bundle Deals (+3)** prices in USD.
- **Full Affiliate Deep-Link Suite**: Automatically generates monetized `s.click` links for:
  - **Coins Direct** (`sourceType=620&channel=coin`)
  - **Coins Hub** (`m.aliexpress.com/p/coin-index/index.html`)
  - **Bundle Deals (3+)** (`ssr/300000512/BundleDeals2` — automatically hidden if verified ineligible)
  - **SuperDeals** (`sourceType=562`)
  - **Direct Link**
- **Smart Link Extraction (SSRF-Safe)**: Handles standard `/item/{id}.html`, mobile share text (Arabic/French/English), `a.aliexpress.com`, `s.click.aliexpress.com`, `star.aliexpress.com`, `coin-index`/`BundleDeals2` URLs, Telegram hidden `text_link` entities, and bare 11–16 digit product IDs in private chats. Completely ignores unrelated messages in groups.
- **Trilingual UX (`ar` / `dz` / `fr`) — Strictly USD Only**:
  - Instant in-place language switching via inline button (`🌐 AR/دارجة/FR`).
  - Bidi-safe USD price formatting (`\u2066$135.70\u2069`) so `$` never flips in Arabic RTL text.
  - Strict Telegram **1024-character** photo caption cap with graceful fallback to text if an image fails.
  - **Copyable Text Mode (`📋`)** with prices and raw affiliate links ready for forwarding to Telegram channels, WhatsApp, or Facebook.
- **Algeria Buyer Intelligence (`ship_to_country=DZ`)**:
  - Free shipping badge vs. paid shipping cost & high-shipping-trap warning (`>= $10` or `>= 35%` of price).
  - Algerian customs threshold warning (`>= $350` USD total by default).
  - Restricted-item customs caution (drones/FPV, walkie-talkies/Baofeng, spy/hidden cameras, GPS trackers, camera glasses).
- **Two-Tier Optional Enrichment**:
  - **Tier 1 (Optional 3rd-Party API Slot)**: Plug in any RapidAPI / JSON AliExpress enrichment provider via `ENRICHMENT_API_BASE_URL`, `ENRICHMENT_API_KEY`, and optional `ENRICHMENT_API_HOST`.
  - **Tier 2 (Public Metadata Fallback)**: Lightweight public SSR metadata check with an automatic monotonic circuit breaker on HTTP 403/429 or challenge responses.
  - Never displays broken placeholders when optional Coins/Bundle/Store-rate fields are unavailable.
- **Secret-Safe Logging**: Redacts bot tokens, `app_secret`, API keys, and HMAC `sign=` signatures across log messages, args, and tracebacks.

---

## Quick Setup

### 1. Prerequisites

- Python **3.12+**
- [`uv`](https://docs.astral.sh/uv/) package manager

### 2. Install Dependencies

```bash
uv sync --dev
```

### 3. Configure `.env`

Copy `.env.example` to `.env` and fill in your credentials:

```env
# Required
TELEGRAM_BOT_TOKEN=123456789:your_telegram_bot_token
ALIEXPRESS_APP_KEY=your_aliexpress_app_key
ALIEXPRESS_APP_SECRET=your_aliexpress_app_secret
ALIEXPRESS_TRACKING_ID=your_tracking_id

# Optional defaults (USD only)
DEFAULT_COUNTRY=DZ
DEFAULT_CURRENCY=USD
DEFAULT_LANGUAGE=ar
ADMIN_USER_IDS=123456789

# Algeria alert thresholds (USD)
CUSTOMS_WARNING_USD=350.0
HIGH_SHIPPING_WARNING_USD=10.0

# RapidAPI AliExpress DataHub (recommended for full Coins, SuperDeals, Bundle, 5★ rating, sales, store %, DZ shipping)
RAPIDAPI_KEY=your_rapidapi_key_here
RAPIDAPI_HOST=aliexpress-datahub.p.rapidapi.com
RAPIDAPI_ENDPOINT=item_detail_2
RAPIDAPI_TIMEOUT_SECONDS=8.0

# Optional generic Tier-1 3rd-party enrichment API slot
ENRICHMENT_API_BASE_URL=
ENRICHMENT_API_KEY=
ENRICHMENT_API_HOST=

# Optional Tier-2 public metadata enrichment
ENABLE_WEB_ENRICHMENT=true
ENRICHMENT_TIMEOUT_SECONDS=4.0
ENRICHMENT_CACHE_TTL_MINUTES=20
ENRICHMENT_COOLDOWN_MINUTES=15

# Bot behavior & storage
MAX_LINKS_PER_MESSAGE=3
USER_COOLDOWN_SECONDS=2.0
DB_PATH=data/bot.db
LOG_LEVEL=INFO
```

> **Tip**: Run `/myid` in a chat with the bot to find your numeric Telegram user ID for `ADMIN_USER_IDS`.

---

## Running the Bot

```bash
uv run python -m ae_bot.main
```

---

## Bot Commands

### User Commands

| Command | Description |
| --- | --- |
| `/start` | Welcome message & quick language selector (`AR` / `الدارجة` / `FR`) |
| `/help` | Usage guide & Coins Hub tip for Algerian buyers |
| `/lang` | Switch preferred language (`ar`, `dz`, or `fr`) |
| `/hot [keywords]` | Browse top trending AliExpress deals (optional keyword filter) |
| `/myid` | Display your Telegram User ID and Chat ID |

### Admin Commands (`ADMIN_USER_IDS` only)

| Command | Description |
| --- | --- |
| `/settracking <id>` | Override AliExpress affiliate tracking ID at runtime |
| `/enrichment on\|off` | Toggle Tier-2 public enrichment at runtime |
| `/stats` | Show usage analytics, active tracking ID, and enricher circuit-breaker health |

---

## Running Tests & Linting

```bash
uv run pytest -v
uv run ruff check src tests
```
