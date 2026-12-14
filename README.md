# Unified Event Extractor & Enricher

A unified **FastAPI + PostgreSQL** web application combining **Data-Extractor** (listing-page & calendar event extraction) and **Record-Exporter** (concurrent detail-page enrichment and multi-format reporting) into a single automated workflow backed by PostgreSQL (`events` and `calenders` tables).

---

## Table of Contents

- [Recent Changes](#recent-changes)
- [Architecture Overview](#architecture-overview)
- [Project Structure](#project-structure)
- [Database Schema](#database-schema)
- [API Endpoints](#api-endpoints)
- [Running on Another System (Detailed Execution Guide)](#running-on-another-system-detailed-execution-guide)
  - [1. Prerequisites](#1-prerequisites)
  - [2. Copy or Clone the Project](#2-copy-or-clone-the-project)
  - [3. Create & Activate a Virtual Environment](#3-create--activate-a-virtual-environment)
  - [4. Install Dependencies & Playwright Chromium](#4-install-dependencies--playwright-chromium)
  - [5. Prepare PostgreSQL](#5-prepare-postgresql)
  - [6. Configure `.env`](#6-configure-env)
  - [7. Initialize & Verify Database Migrations](#7-initialize--verify-database-migrations)
  - [8. Execute the Application](#8-execute-the-application)
  - [9. Verify & Use the Application](#9-verify--use-the-application)
- [Configuration Reference](#configuration-reference)
- [Troubleshooting on a New System](#troubleshooting-on-a-new-system)

---

## Recent Changes

- **Refactored Backend Package (`extractor_app/` + `app/` shim)**: Moved backend source modules into `extractor_app/` while keeping `app/__init__.py` as an import compatibility bridge so existing commands (`python run.py`, `uvicorn app.main:app`, `python -m app.db.migrations`) continue working without changes.
- **UI Enhancements (`static/index.html`, `static/js/app.js`)**:
  - Added the **Fetch** button (`POST /api/pipeline/enrich-pending`) to manually enrich pending or incomplete rows already stored in PostgreSQL without re-running listing extraction.
  - Added **Source-wise Extraction Summary** (per-source extracted and newly inserted counts plus totals) and updated **Live Extraction Results** to stream newly inserted rows during Phase A and refresh them when Phase B completes.
- **Database Migrations (`002`–`004`) & Startup Resilience**:
  - Added `migrations/002_allow_incomplete_events.sql` to permit nullable `event_date`, `event_name`, and `registration_link` for partial/linkless events.
  - Added `migrations/003_registration_link_source_uniqueness.sql` replacing global link uniqueness with composite per-source uniqueness on `(registration_link, COALESCE(source_website, ''))` (`uq_events_registration_link_source`).
  - Added `migrations/004_widen_event_text_columns.sql` widening `host_name`, `host_link`, `registration_status`, `location`, `registration_link`, and `source_website` from `VARCHAR(...)` to `TEXT` (removing field-length truncation in `repository.py`).
  - Added `app.state.migration_error` tracking in `extractor_app/main.py` with automatic `apply_migrations()` retries on `GET /api/health` and `POST /api/pipeline/run` if PostgreSQL wasn't ready at server startup.
- **Extraction, Fetching & Enrichment Improvements**:
  - Preserved commas and semicolons inside URL query parameters (e.g. `?tags=ai,ml`) while splitting multi-URL inputs cleanly (`url_handler.py`).
  - Improved listing pagination and JS-render detection (`fetcher.py`): recursive `__NEXT_DATA__` inspection (`props.pageProps.initialData`), `[data-infinite-scroll]` / load-more / `aria-label="Next"` / `.pagination` detection, virtualized generic card snapshots, `past_events`/`pastEvents` API support, HTTP/2 pseudo-header stripping, non-HTML rejection, and `MAX_LISTING_PAGES` pagination forwarding for calendar crawls.
  - Improved timezone-aware date/time/region/field extraction (`extractor.py`, `date_utils.py`, `region_utils.py`, `instruction_parser.py`, `field_detectors.py`): prefers localized API/Next timezone hints over unlocalized UTC JSON-LD timestamps, supports `MM-DD-YYYY`, date/time ranges, timezone suffixes, city-alias matching across comma-separated locations, and stricter calendar/button filtering.
  - Hardened manual **Fetch** & Phase-B enrichment (`record_exporter/service.py`, `page_scraper.py`, `db/repository.py`): stopped infinite re-fetching of optional fields (`host_link`, `registration_status`, `location`, `event_time`), skipped linkless rows accurately (`skipped_no_link_count`), preserved existing valid `registration_link` values on 404/title mismatches when `event_information` is already valid, counted field-only updates accurately, and applied rate limiting with `403`/`429` deferral to Playwright fallbacks.

---

## Architecture Overview

1. **Unified Frontend (`static/`)**:
   - Single-page web UI served at `/` (`static/index.html`, `static/css/style.css`, `static/js/app.js`).
   - Displays live PostgreSQL health (`GET /api/health`), accepts one or more listing URLs plus a plain-English extraction instruction and optional topic filter toggle, and offers both **Start Extraction & Enrichment** (`POST /api/pipeline/run`) and manual **Fetch** (`POST /api/pipeline/enrich-pending`).
   - Streams live NDJSON progress separately for **Phase A (Extraction & DB Insert)** and **Phase B (Detail Enrichment)**, alongside **Source-wise Extraction Summary** and **Live Extraction Results**.

2. **Data-Extractor Module (`extractor_app/data_extractor/`, imported as `app.data_extractor`)**:
   - **URL & Instruction Processing**: Cleans and validates multiline/comma-separated URLs while preserving query-string delimiters (`url_handler.py`) and builds a typed extraction plan with optional topic-keyword detection (`instruction_parser.py`, `synonyms.py`).
   - **Hybrid Fetching (`fetcher.py`)**: Uses an SSRF-safe `httpx` fast-path (filtering out non-HTML/XML/JSON/text responses) and switches to a shared headless **Playwright Chromium** instance for JS-heavy pages (including `lu.ma` / `luma.com`, Eventbrite, Meetup, and SPA shells), supporting pagination (`next_listing_page`, `MAX_LISTING_PAGES`), infinite scrolling, "Load More" controls, filter tabs, virtualized card snapshots, and XHR/fetch JSON payload capture.
   - **Multi-Strategy Extraction (`extractor.py`)**: Extracts structured events using JSON-LD (preferring localized event timezone hints over unlocalized UTC timestamps), embedded/XHR JSON, repeated DOM cards (`field_detectors.py`), heading sections, label rules, and HTML tables. Also discovers calendar links (`extract_calendars_from_html`), saves them to `calenders`, and crawls stored calendar URLs (`extract_events_from_stored_calendars`).
   - **Normalization & Deduplication (`date_utils.py`, `region_utils.py`, `service.py`)**: Standardizes dates (including ranges, numeric formats, and >180-day rollover), 24h times, hosts, and inferred regions (prioritizing event geo city over source defaults); normalizes paginated/calendar origin links back to submitted `Source Website` values; deduplicates canonical links (`lu.ma` ↔ `luma.com` aliasing and tracking-parameter stripping); optionally filters by topic; and batch-upserts into PostgreSQL without advancing sequence IDs on duplicates.

3. **Record-Exporter Module (`extractor_app/record_exporter/`, imported as `app.record_exporter`)**:
   - **Concurrent Enrichment (`page_scraper.py`, `service.py`)**: Queries PostgreSQL for rows with valid `registration_link` values and pending core fields (`event_date`, `event_name`) or missing/incomplete `event_information`, excludes linkless rows while counting `skipped_no_link_count`, fetches detail pages concurrently (`httpx` + rate-limited shared Playwright fallback with `403`/`429` deferral), validates occurrence/title/date matches cleanly, preserves valid links when `event_information` is already populated, and updates PostgreSQL rows **in place** by `id`.
   - **Multi-Format Exports (`exporters/`, `zip_builder.py`)**: Generates **Excel (`.xlsx`)**, **CSV (`.csv`)**, **JSON (`.json`)**, and Unicode-safe **PDF (`.pdf`)** using bundled DejaVu Sans fonts (`extractor_app/assets/fonts/`). Supports **Combined Summary** mode (multi-sheet Excel by date, flat CSV/JSON, multi-page PDF) and **Per-Event ZIP** mode (`individual`), with spreadsheet formula-injection sanitization (`=`, `+`, `-`, `@`). Maximum `500` records per export (`MAX_RECORDS_PER_EXPORT`).

4. **Shared PostgreSQL Layer (`extractor_app/db/`, `migrations/`)**:
   - Thread-safe `psycopg2.pool.ThreadedConnectionPool` (`connection.py`) with automatic database creation (`ensure_database_exists`), transactional context managers, and password redaction.
   - Versioned SQL migration runner (`migrations.py`) tracking applied scripts in `schema_migrations`, executed on FastAPI startup with automatic recovery retry on `/api/health` and `/api/pipeline/run`.
   - Gapless ID sequence alignment, occurrence matching, and duplicate-safe per-source upserts (`repository.py`).

5. **Security & Logging (`extractor_app/utils/`, imported as `app.utils`)**:
   - **SSRF Guard (`url_safety.py`)**: Restricts outbound scraping to `http`/`https` public endpoints; blocks `localhost`, `.local`/`.internal`/`.arpa` hostnames, loopback/private/link-local IPs, and unsafe redirects/DNS targets.
   - **Secret-Redacting Logger (`logger.py`)**: Strips `DB_PASSWORD` from all log messages before writing to stdout.

---

## Project Structure

```text
Data_Extractor/
├── run.py                                       # Uvicorn server entry point
├── requirements.txt                             # Python package dependencies
├── .env.example                                 # Environment configuration template
├── .env                                         # Local environment secrets (not committed)
├── app/
│   └── __init__.py                              # Exposes extractor_app/* under the `app` package path
├── migrations/
│   ├── 001_create_events_table.sql              # Initial schema & indexes for events & calenders tables
│   ├── 002_allow_incomplete_events.sql          # Drops NOT NULL on event_date, event_name, registration_link
│   ├── 003_registration_link_source_uniqueness.sql # Composite unique index on (registration_link, source_website)
│   └── 004_widen_event_text_columns.sql         # Widens host/location/status/link/source columns to TEXT
├── static/
│   ├── index.html                               # Unified Web UI (Extraction, Fetch, Source Summary, Live Results)
│   ├── css/style.css                            # UI styles
│   └── js/app.js                                # NDJSON progress streaming & live extraction results
└── extractor_app/
    ├── main.py                                  # FastAPI app, lifespan migrations, static & API mounts
    ├── config.py                                # .env loader & runtime settings
    ├── schemas.py                               # Pydantic API & page detail schemas
    ├── assets/fonts/                            # Bundled DejaVuSans & DejaVuSans-Bold TTF fonts
    ├── data_extractor/                          # Listing scraper, parser, normalizer & orchestrator
    ├── record_exporter/                         # Detail-page enricher & xlsx/csv/json/pdf exporters
    ├── db/                                      # PostgreSQL pool, migrations, & repository operations
    ├── routes/                                  # FastAPI routers (/api/pipeline/*, /api/events, /api/export/*)
    └── utils/                                   # SSRF URL safety, HTML soup helpers, secret-safe logger
```

---

## Database Schema

Managed by `migrations/001`–`004` and `extractor_app/db/migrations.py`:

- **`events`**:
  - `id` (`SERIAL PRIMARY KEY`)
  - `event_date` (`DATE`, nullable via `002`)
  - `event_time` (`TIME`)
  - `event_name` (`TEXT`, nullable via `002`)
  - `host_name` (`TEXT`, widened from `VARCHAR(255)` via `004`)
  - `host_link` (`TEXT`, widened from `VARCHAR(255)` via `004`)
  - `registration_status` (`TEXT`, widened from `VARCHAR(50)` via `004`)
  - `location` (`TEXT`, widened from `VARCHAR(100)` via `004`)
  - `region` (`TEXT`)
  - `registration_link` (`TEXT`, nullable via `002`, widened from `VARCHAR(255)` via `004`)
  - `source_website` (`TEXT`, widened from `VARCHAR(255)` via `004`)
  - `event_information` (`TEXT DEFAULT NULL`)
  - `created_at` (`TIMESTAMP DEFAULT CURRENT_TIMESTAMP`)
  - Composite unique index `uq_events_registration_link_source` on `(registration_link, (COALESCE(source_website, '')))` (`003_registration_link_source_uniqueness.sql`), allowing the same event registration link to exist across separate `source_website` listings while keeping `NULL` registration links distinct.
  - Secondary indexes: `idx_events_source_website`, `idx_events_date`, `idx_events_region`, and `idx_events_pending_enrichment`.
- **`calenders`**:
  - `id` (`SERIAL PRIMARY KEY`)
  - `calender_name` (`TEXT NOT NULL`)
  - `calender_link` (`TEXT NOT NULL UNIQUE`)
  - Unique index `uq_calenders_calender_link` on non-empty links.
- **`schema_migrations`**:
  - `version` (`VARCHAR(255) PRIMARY KEY`), `applied_at` (`TIMESTAMPTZ`).

---

## API Endpoints

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Serves the Unified Web UI (`static/index.html`) |
| `GET` | `/api/health` | Retries startup migrations if needed, verifies PostgreSQL connectivity, and returns `{ status, database, total_events }` |
| `GET` | `/api/events` | Lists stored events (`?limit=500&source_website=...`, `limit` between `1` and `2000`) |
| `GET` | `/api/calenders` | Lists stored calendar URLs (`?limit=500`, `limit` between `1` and `2000`) |
| `POST` | `/api/pipeline/run` | Retries pending startup migrations if needed and streams NDJSON progress for Phase A (extraction + DB upsert + calendar crawl) and Phase B (enrichment) |
| `POST` | `/api/pipeline/enrich-pending` | Streams NDJSON progress (`enrichment_progress`, `done`, `error`) while enriching pending or incomplete stored events (backing the UI **Fetch** button) |
| `POST` | `/api/pipeline/extract-calendars` | Scrapes all URLs in `calenders`, upserts into `events`, and enriches them (`?include_past_tabs=false`) |
| `POST` | `/api/export/{fmt}` | Exports `xlsx`, `csv`, `json`, or `pdf` (`mode`: `"summary"` or `"individual"`, optional `event_ids`) |

---

## Running on Another System (Detailed Execution Guide)

Follow these steps to transfer, configure, and execute the application cleanly on a fresh Windows, Linux, or macOS machine.

### 1. Prerequisites

Ensure the target system has:
- **Python 3.10 or higher** (tested on **Python 3.11+**) with `pip` and `venv`.
- **PostgreSQL 13+** installed and running locally (or an accessible remote PostgreSQL instance).
- **Internet access** during setup (to download Python packages and Playwright Chromium) and during execution (to scrape external listing/event URLs).

Verify Python on the target machine:

```powershell
# Windows (PowerShell)
python --version
```

```bash
# Linux / macOS
python3 --version
```

---

### 2. Copy or Clone the Project

Move the entire `Data_Extractor` folder (or `git clone` the repository) onto the target machine.
Make sure you **do not** copy a `.venv/` folder from another OS/machine — always create a fresh virtual environment on the target system. If copying `.env`, verify the credentials match the target system's PostgreSQL instance.

Open a terminal and change into the **project root directory** (the folder containing `run.py`, `requirements.txt`, `app/`, and `extractor_app/`):

```powershell
cd path\to\Data_Extractor
```

> **Important:** Always run commands from the project root directory (`Data_Extractor/`) so Python resolves `app.*` (via `app/__init__.py` -> `extractor_app/`), `.env`, `migrations/`, and `static/` correctly.

---

### 3. Create & Activate a Virtual Environment

#### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

*(If recreating an existing environment on Windows first run `deactivate` and `Remove-Item -Recurse -Force .venv`.)*

> If PowerShell blocks script activation (`running scripts is disabled on this system`), run:
> ```powershell
> Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
> .\.venv\Scripts\Activate.ps1
> ```
> Or use CMD (`.\.venv\Scripts\activate.bat`), or invoke `.\.venv\Scripts\python.exe` directly without activating.

#### Linux / macOS (bash / zsh)

```bash
python3 -m venv .venv
source .venv/bin/activate
```

---

### 4. Install Dependencies & Playwright Chromium

With the virtual environment activated:

#### Windows / macOS

```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium
```

#### Linux (Ubuntu / Debian / Headless Server)

Linux servers typically need Chromium's system shared libraries (`libnss3`, `libgbm1`, fonts, etc.):

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium --with-deps
```

*(If `--with-deps` requires root privileges, run `sudo .venv/bin/playwright install-deps chromium` and then `python -m playwright install chromium`.)*

---

### 5. Prepare PostgreSQL

1. **Ensure PostgreSQL is running**:
   - **Windows**: Open **Services** (`services.msc`) and confirm `postgresql-x64-*` is **Running**, or check via PowerShell:
     ```powershell
     Get-Service postgresql*
     ```
   - **Linux**:
     ```bash
     sudo systemctl enable --now postgresql
     pg_isready -h localhost -p 5432
     ```
   - **macOS (Homebrew)**:
     ```bash
     brew services start postgresql@16
     ```

2. **Database Permissions & Password Requirement**:
   - `extractor_app/config.py` requires **non-empty** values for `DB_HOST`, `DB_NAME`, `DB_USER`, and `DB_PASSWORD`. Trust-auth with an empty `DB_PASSWORD` is rejected by `validate_db_config()`.
   - On first run, `extractor_app/db/connection.py` (`ensure_database_exists()`) connects to the `postgres` maintenance database and automatically creates `DB_NAME` if it does not already exist.
   - Therefore, your `DB_USER` needs permission to connect to `postgres` and create databases (`CREATEDB` or superuser, e.g., `postgres`).
   - If you use a restricted/managed PostgreSQL host where `CREATE DATABASE` is disabled, pre-create the target database manually in PostgreSQL first, then point `DB_NAME` to it in `.env`.
   - **Note on default `DB_NAME`**: `.env.example` defaults `DB_NAME` to `popular events in san francisco`. The application handles spaces safely via quoted identifiers, or you may set a simpler name such as `DB_NAME=event_extractor`. If querying manually in `psql`, quote names with spaces:
     ```sql
     \c "popular events in san francisco"
     ```

---

### 6. Configure `.env`

Create `.env` from `.env.example` in the project root:

```powershell
# Windows (PowerShell)
Copy-Item .env.example .env
```

```bash
# Linux / macOS
cp .env.example .env
```

Edit `.env` with the target system's PostgreSQL credentials:

```dotenv
DB_HOST=localhost
DB_PORT=5432
DB_NAME=popular events in san francisco
DB_USER=postgres
DB_PASSWORD=your_actual_postgres_password

# Optional server, pool & scraping overrides
# APP_HOST=0.0.0.0
# APP_PORT=8000
# DB_POOL_MIN=1
# DB_POOL_MAX=10
# DB_CONNECT_TIMEOUT=10
# MAX_LISTING_PAGES=10
```

---

### 7. Initialize & Verify Database Migrations

Run the migration CLI before starting (or after updating) the server to confirm PostgreSQL credentials, create the database (if missing), and apply all SQL files in `migrations/`:

```powershell
python -m app.db.migrations
```

Expected output on a fresh database:

```text
Database 'popular events in san francisco' ready. Applied migrations: ['001_create_events_table.sql', '002_allow_incomplete_events.sql', '003_registration_link_source_uniqueness.sql', '004_widen_event_text_columns.sql']
```

*(On subsequent runs, `Applied migrations: up-to-date` is printed. FastAPI also runs `apply_migrations()` automatically on startup and retries automatically on `/api/health` and `/api/pipeline/run` if startup occurred while PostgreSQL was down.)*

---

### 8. Execute the Application

Start the unified Uvicorn server from the project root with your virtual environment activated:

```powershell
python run.py
```

Alternative direct Uvicorn invocations:

```powershell
# Custom port or local-only bind
uvicorn app.main:app --host 127.0.0.1 --port 8000

# Development mode with auto-reload
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Expected startup log output:

```text
HH:MM:SS | INFO    | unified_event_app | PostgreSQL ready (applied migrations: up-to-date)
INFO:     Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)
```

---

### 9. Verify & Use the Application

1. **Open the Web UI**:
   - On the same machine, open **`http://localhost:8000`** (or `http://127.0.0.1:8000`) in your browser.
   - *(Do not navigate directly to `http://0.0.0.0:8000` in Windows browsers; `0.0.0.0` is only the server bind address.)*
   - Check the top-right status badge: it should turn green and show `PostgreSQL: <database> (<count> events)`.

2. **Run Extraction + Enrichment via UI**:
   - Enter one or more listing URLs (one per line, e.g. `https://lu.ma/sf`).
   - Enter a plain-English extraction description (e.g. `Popular events in San Francisco`).
   - Optionally toggle topic keyword filtering.
   - Click **Start Extraction & Enrichment** to run both **Phase A** (extraction + calendar crawl + PostgreSQL upsert) and **Phase B** (detail-page scraping + in-place `event_information` update).
   - Or click **Fetch** to enrich any already-stored pending/incomplete rows in PostgreSQL via `/api/pipeline/enrich-pending`.
   - Review **Source-wise Extraction Summary** and **Live Extraction Results** (newly inserted rows from the current run, updated once Phase B finishes).

3. **Verify via API (optional CLI check)**:

```bash
# Health check
curl http://localhost:8000/api/health

# Run full extraction + enrichment pipeline (NDJSON stream)
curl -N -X POST http://localhost:8000/api/pipeline/run \
  -H "Content-Type: application/json" \
  -d '{"urls":"https://lu.ma/sf","description":"Popular events in San Francisco","apply_topic_filter":true}'

# Enrich pending stored events only (NDJSON stream)
curl -N -X POST http://localhost:8000/api/pipeline/enrich-pending

# List stored events
curl "http://localhost:8000/api/events?limit=20"

# Export combined Excel report
curl -X POST http://localhost:8000/api/export/xlsx \
  -H "Content-Type: application/json" \
  -d '{"mode":"summary"}' \
  --output unified_events.xlsx
```

---

## Configuration Reference

All settings are read in `extractor_app/config.py` from environment variables or `.env`:

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `DB_HOST` | Yes | `localhost` | PostgreSQL hostname or IP |
| `DB_PORT` | No | `5432` | PostgreSQL TCP port |
| `DB_NAME` | Yes | `popular events in san francisco` | Target PostgreSQL database name |
| `DB_USER` | Yes | *(empty — must be set)* | PostgreSQL username |
| `DB_PASSWORD` | Yes | *(empty — must be set)* | PostgreSQL password (must be non-empty) |
| `APP_HOST` | No | `0.0.0.0` | Server bind address (`127.0.0.1` for local-only) |
| `APP_PORT` | No | `8000` | HTTP server port |
| `DB_POOL_MIN` | No | `1` | Minimum `ThreadedConnectionPool` size |
| `DB_POOL_MAX` | No | `10` | Maximum `ThreadedConnectionPool` size |
| `DB_CONNECT_TIMEOUT` | No | `10` | PostgreSQL connection timeout in seconds |
| `MAX_LISTING_PAGES` | No | `10` | Maximum listing/pagination pages followed per URL (min `1`) |

---

## Troubleshooting on a New System

- **`Missing required PostgreSQL configuration in .env: DB_PASSWORD` (or `DB_USER`)**:
  Ensure `.env` exists in the project root (not just `.env.example`) and both `DB_USER` and `DB_PASSWORD` are non-empty.
- **`Failed to verify/create PostgreSQL database ...`**:
  Confirm PostgreSQL is running, `DB_HOST`/`DB_PORT` are reachable, credentials are valid, and `DB_USER` has access to the `postgres` DB + `CREATEDB` privilege (or create the database manually beforehand). If PostgreSQL starts after the web server, calling `GET /api/health` or `POST /api/pipeline/run` retries `apply_migrations()` automatically.
- **`Existing events conflict on registration link and source URL` (during migration `003`)**:
  An existing database has duplicate rows sharing the same `(registration_link, COALESCE(source_website, ''))`. Inspect the `DETAIL` JSON IDs returned by PostgreSQL, deduplicate the conflicting rows in `events`, and re-run `python -m app.db.migrations`.
- **Playwright fails with `Executable doesn't exist` or missing shared library errors**:
  Run `python -m playwright install chromium` inside the active virtual environment. On Linux, run `python -m playwright install chromium --with-deps`.
- **`ModuleNotFoundError: No module named 'app'`**:
  Run commands from the `Data_Extractor/` project root directory using the `.venv` Python interpreter (so `app/__init__.py` can load `extractor_app/`).
- **Port `8000` already in use**:
  Set `APP_PORT=8001` in `.env` (or pass `--port 8001` to `uvicorn`) and open `http://localhost:8001`.
- **Accessing from another device on the same network**:
  Keep `APP_HOST=0.0.0.0`, open TCP port `8000` (or `APP_PORT`) in the host firewall, and browse to `http://<host-machine-ip>:8000`.
- **URL rejected with `Blocked URL` / SSRF error**:
  `extractor_app/utils/url_safety.py` intentionally blocks non-HTTP(S) URLs, `localhost`, `.local`/`.internal`/`.arpa` domains, and private/loopback IP addresses. Only public `http://` or `https://` URLs are allowed.
