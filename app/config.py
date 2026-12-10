"""Unified configuration loaded from environment variables (.env) and defaults."""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BASE_DIR / "app"
STATIC_DIR = BASE_DIR / "static"
MIGRATIONS_DIR = BASE_DIR / "migrations"
FONTS_DIR = APP_DIR / "assets" / "fonts"

load_dotenv(BASE_DIR / ".env")

# Server settings
HOST = os.getenv("APP_HOST", "0.0.0.0")
PORT = int(os.getenv("APP_PORT", "8000"))

# PostgreSQL settings (loaded strictly from environment / .env)
DB_HOST = os.getenv("DB_HOST", "localhost").strip()
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME", "popular events in san francisco").strip()
DB_USER = os.getenv("DB_USER", "").strip()
DB_PASSWORD = os.getenv("DB_PASSWORD", "")

DB_POOL_MIN = int(os.getenv("DB_POOL_MIN", "1"))
DB_POOL_MAX = int(os.getenv("DB_POOL_MAX", "10"))
DB_CONNECT_TIMEOUT = int(os.getenv("DB_CONNECT_TIMEOUT", "10"))

# Data-Extractor scraping settings
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
LISTING_TIMEOUT_SECONDS = 35
MAX_SCROLLS = 100
MAX_LISTING_PAGES = max(1, int(os.getenv("MAX_LISTING_PAGES", "10")))

# Record-Exporter enrichment settings
PAGE_FETCH_TIMEOUT_SECONDS = 20.0
PAGE_FETCH_RETRIES = 3
PAGE_FETCH_MAX_CONCURRENCY = 4
BROWSER_FALLBACK_MAX_CONCURRENCY = 2
PAGE_FETCH_DELAY_SECONDS = 0.45
MAX_RECORDS_PER_EXPORT = 500


def validate_db_config() -> None:
    """Validates that required database environment settings are configured."""
    missing = [
        name
        for name, val in (
            ("DB_HOST", DB_HOST),
            ("DB_NAME", DB_NAME),
            ("DB_USER", DB_USER),
            ("DB_PASSWORD", DB_PASSWORD),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"Missing required PostgreSQL configuration in .env: {', '.join(missing)}"
        )
