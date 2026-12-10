# Unified Event Extractor & Enricher

A unified **FastAPI + PostgreSQL** web application combining **Data-Extractor** (listing-page & calendar event extraction) and **Record-Exporter** (concurrent detail-page enrichment and multi-format reporting) into a single automated workflow backed by PostgreSQL (`events` and `calenders` tables).

---

## Table of Contents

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

## Architecture Overview

1. **Unified Frontend (`static/`)**:
   - Single-page web UI served at `/` (`static/index.html`, `static/css/style.css`, `static/js/app.js`).
   - Displays live PostgreSQL health (`GET /api/health`), accepts one or more listing URLs plus a plain-English extraction instruction and optional topic filter toggle, streams live NDJSON progress separately for **Phase A (Extraction & DB Insert)** and **Phase B (Detail Enrichment)**, renders stored PostgreSQL rows, and exports combined or per-event ZIP reports.

2. **Data-Extractor Module (`app/data_extractor/`)**:
   - **URL & Instruction Processing**: Cleans and validates multiline/comma-separated URLs (`url_handler.py`) and builds a typed extraction plan with optional topic-keyword detection (`instruction_parser.py`, `synonyms.py`).
   - **Hybrid Fetching (`fetcher.py`)**: Uses an SSRF-safe `httpx` fast-path and automatically switches to a shared headless **Playwright Chromium** instance for JS-heavy pages (including `lu.ma` / `luma.com`, Eventbrite, Meetup, and SPA shells), supporting infinite scrolling, "Load More" button clicks, filter tabs, and XHR/fetch JSON payload capture.
   - **Multi-Strategy Extraction (`extractor.py`)**: Extracts structured events using JSON-LD, embedded/XHR JSON, repeated DOM cards (`field_detectors.py`), heading sections, label rules, and HTML tables. Also discovers calendar links (`extract_calendars_from_html`), saves them to `calenders`, and crawls stored calendar URLs (`extract_events_from_stored_calendars`).
   - **Normalization & Deduplication (`date_utils.py`, `region_utils.py`, `service.py`)**: Standardizes dates, 24h times, hosts, and inferred regions; deduplicates canonical links (`lu.ma` ↔ `luma.com` aliasing and tracking-parameter stripping); optionally filters by topic; and batch-upserts into PostgreSQL without advancing sequence IDs on duplicates.

3. **Record-Exporter Module (`app/record_exporter/`)**:
   - **Concurrent Enrichment (`page_scraper.py`, `service.py`)**: Queries PostgreSQL for rows with valid `registration_link` values and missing/incomplete `event_information`, fetches detail pages concurrently (`httpx` + shared Playwright fallback + per-host rate limiting and `429` backoff), extracts clean structured sections, and updates `event_information` **in place** by `id` (never creating duplicate rows).
   - **Multi-Format Exports (`exporters/`, `zip_builder.py`)**: Generates **Excel (`.xlsx`)**, **CSV (`.csv`)**, **JSON (`.json`)**, and Unicode-safe **PDF (`.pdf`)** using bundled DejaVu Sans fonts (`app/assets/fonts/`). Supports **Combined Summary** mode (multi-sheet Excel by date, flat CSV/JSON, multi-page PDF) and **Per-Event ZIP** mode (`individual`), with spreadsheet formula-injection sanitization (`=`, `+`, `-`, `@`). Maximum `500` records per export (`MAX_RECORDS_PER_EXPORT`).

4. **Shared PostgreSQL Layer (`app/db/`, `migrations/`)**:
   - Thread-safe `psycopg2.pool.ThreadedConnectionPool` (`connection.py`) with automatic database creation (`ensure_database_exists`), transactional context managers, and password redaction.
   - Versioned SQL migration runner (`migrations.py`) tracking applied scripts in `schema_migrations`.
   - Gapless ID sequence alignment and duplicate-safe upserts (`repository.py`).

5. **Security & Logging (`app/utils/`)**:
   - **SSRF Guard (`url_safety.py`)**: Restricts outbound scraping to `http`/`https` public endpoints; blocks `localhost`, `.local`/`.internal`/`.arpa` hostnames, loopback/private/link-local IPs, and unsafe redirects/DNS targets.
   - **Secret-Redacting Logger (`logger.py`)**: Strips `DB_PASSWORD` from all log messages before writing to stdout.

---

## Project Structure

```text
Data_Extractor/
├── run.py                          # Uvicorn server entry point
├── requirements.txt                # Python package dependencies
├── .env.example                    # Environment configuration template
├── .env                            # Local environment secrets (not committed)
├── migrations/
│   └── 001_create_events_table.sql # Initial schema for events & calenders tables
├── static/
│   ├── index.html                  # Unified Web UI
│   ├── css/style.css               # UI styles
│   └── js/app.js                   # NDJSON streaming & export client
└── app/
    ├── main.py                     # FastAPI app, lifespan migrations, static & API mounts
    ├── config.py                   # .env loader & runtime settings
    ├── schemas.py                  # Pydantic API & page detail schemas
    ├── assets/fonts/               # Bundled DejaVuSans & DejaVuSans-Bold TTF fonts
    ├── data_extractor/             # Listing scraper, parser, normalizer & orchestrator
    ├── record_exporter/            # Detail-page enricher & xlsx/csv/json/pdf exporters
    ├── db/                         # PostgreSQL pool, migrations, & repository operations
    ├── routes/                     # FastAPI routers (/api/pipeline/*, /api/events, /api/export/*)
    └── utils/                      # SSRF URL safety, HTML soup helpers, secret-safe logger
```

---

## Database Schema

Managed by `migrations/001_create_events_table.sql` and `app/db/migrations.py`:

- **`events`**:
  - `id` (`SERIAL PRIMARY KEY`)
  - `event_date` (`DATE NOT NULL`)
  - `event_time` (`TIME`)
  - `event_name` (`TEXT NOT NULL`)
  - `host_name` (`VARCHAR(255)`)
  - `host_link` (`VARCHAR(255)`)
  - `registration_status` (`VARCHAR(50)`)
  - `location` (`VARCHAR(100)`)
  - `region` (`TEXT`)
  - `registration_link` (`VARCHAR(255) NOT NULL UNIQUE`)
  - `source_website` (`VARCHAR(255)`)
  - `event_information` (`TEXT DEFAULT NULL`)
  - `created_at` (`TIMESTAMP DEFAULT CURRENT_TIMESTAMP`)
  - Indexes on `registration_link` (unique non-empty), `source_website`, `event_date`, `region`, and pending enrichment rows.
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
| `GET` | `/api/health` | Verifies PostgreSQL connectivity and returns `{ status, database, total_events }` |
| `GET` | `/api/events` | Lists stored events (`?limit=500&source_website=...`, `limit` between `1` and `2000`) |
| `GET` | `/api/calenders` | Lists stored calendar URLs (`?limit=500`, `limit` between `1` and `2000`) |
| `POST` | `/api/pipeline/run` | Streams NDJSON progress for Phase A (extraction + DB upsert + calendar crawl) and Phase B (enrichment) |
| `POST` | `/api/pipeline/enrich-pending` | Streams NDJSON progress while enriching any stored rows still missing/incomplete in `event_information` |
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

Verify Python and PostgreSQL CLI (optional) on the target machine:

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

Open a terminal and change into the **project root directory** (the folder containing `run.py`, `requirements.txt`, and `app/`):

```powershell
cd path\to\Data_Extractor
```

> **Important:** Always run commands from the project root directory (`Data_Extractor/`) so Python resolves `app.*`, `.env`, `migrations/`, and `static/` correctly.

---

### 3. Create & Activate a Virtual Environment

#### Windows (PowerShell)
---Deactivate and remove the current .venv:powershell :
deactivate
Remove-Item -Recurse -Force .venv
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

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
   - `app/config.py` requires **non-empty** values for `DB_HOST`, `DB_NAME`, `DB_USER`, and `DB_PASSWORD`. Trust-auth with an empty `DB_PASSWORD` is rejected by `validate_db_config()`.
   - On first run, `app/db/connection.py` (`ensure_database_exists()`) connects to the `postgres` maintenance database and automatically creates `DB_NAME` if it does not already exist.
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

# Optional server & pool overrides
# APP_HOST=0.0.0.0
# APP_PORT=8000
# DB_POOL_MIN=1
# DB_POOL_MAX=10
# DB_CONNECT_TIMEOUT=10
```

---

### 7. Initialize & Verify Database Migrations

Run the migration CLI before starting the server to confirm PostgreSQL credentials, create the database (if missing), and apply `migrations/001_create_events_table.sql`:

```powershell
python -m app.db.migrations
```

Expected output:

```text
Database 'popular events in san francisco' ready. Applied migrations: ['001_create_events_table.sql']
```

*(On subsequent runs, `Applied migrations: up-to-date` is printed. Note that FastAPI also runs `apply_migrations()` automatically on startup.)*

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
   - Click **Start Extraction & Enrichment**.
   - Watch **Phase A** (extraction + calendar crawl + PostgreSQL upsert) and **Phase B** (detail-page scraping + in-place `event_information` update) stream live.
   - Export stored rows using **Combined Report (All Rows)** or **Per-Event Files (ZIP)** in **Excel (`.xlsx`)**, **CSV**, **JSON**, or **PDF**.

3. **Verify via API (optional CLI check)**:

```bash
# Health check
curl http://localhost:8000/api/health

# Run full extraction + enrichment pipeline (NDJSON stream)
curl -N -X POST http://localhost:8000/api/pipeline/run \
  -H "Content-Type: application/json" \
  -d '{"urls":"https://lu.ma/sf","description":"Popular events in San Francisco","apply_topic_filter":true}'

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

All settings are read in `app/config.py` from environment variables or `.env`:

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

---

## Troubleshooting on a New System

- **`Missing required PostgreSQL configuration in .env: DB_PASSWORD` (or `DB_USER`)**:
  Ensure `.env` exists in the project root (not just `.env.example`) and both `DB_USER` and `DB_PASSWORD` are non-empty.
- **`Failed to verify/create PostgreSQL database ...`**:
  Confirm PostgreSQL is running, `DB_HOST`/`DB_PORT` are reachable, credentials are valid, and `DB_USER` has access to the `postgres` DB + `CREATEDB` privilege (or create the database manually beforehand).
- **Playwright fails with `Executable doesn't exist` or missing shared library errors**:
  Run `python -m playwright install chromium` inside the active virtual environment. On Linux, run `python -m playwright install chromium --with-deps`.
- **`ModuleNotFoundError: No module named 'app'`**:
  Run commands from the `Data_Extractor/` project root directory using the `.venv` Python interpreter.
- **Port `8000` already in use**:
  Set `APP_PORT=8001` in `.env` (or pass `--port 8001` to `uvicorn`) and open `http://localhost:8001`.
- **Accessing from another device on the same network**:
  Keep `APP_HOST=0.0.0.0`, open TCP port `8000` (or `APP_PORT`) in the host firewall, and browse to `http://<host-machine-ip>:8000`.
- **URL rejected with `Blocked URL` / SSRF error**:
  `app/utils/url_safety.py` intentionally blocks non-HTTP(S) URLs, `localhost`, `.local`/`.internal` domains, and private/loopback IP addresses. Only public `http://` or `https://` URLs are allowed.
