"""Shared PostgreSQL repository for the single `events` table."""

from __future__ import annotations

from collections import defaultdict, deque
import datetime
import logging
import re
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

from psycopg2 import Error as PsycopgError
from psycopg2 import sql
from psycopg2.extras import RealDictCursor, execute_values

from app.data_extractor.date_utils import format_time_24h, parse_date_label
from app.data_extractor.event_identity import event_name_key, event_url_key, is_event_name, resolve_event_detail_link, resolve_event_link
from app.db.connection import get_connection, get_cursor
from app.record_exporter.content_quality import SOFT_ERROR_PATTERN, is_error_only_information

logger = logging.getLogger("unified_event_app")

EVENT_COLUMNS = (
    "id",
    "event_date",
    "event_time",
    "event_name",
    "host_name",
    "host_link",
    "registration_status",
    "location",
    "region",
    "registration_link",
    "source_website",
    "event_information",
)


def _clean_field(val: Any) -> str | None:
    if val is None:
        return None
    text = str(val).strip()
    if not text or text.lower() in ("not found", "none", "null"):
        return None
    return text


_TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "fbclid",
    "gclid",
}
_INTERNAL_LUMA_PATH_RE = re.compile(r"/(?:calev|evt)-[A-Za-z0-9_-]+$", re.IGNORECASE)


def _strip_tracking_params(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if not parsed.query:
        return (url or "").strip()
    filtered = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    return urlunparse(parsed._replace(query=urlencode(filtered)))


def _canonical_link_key(link: str) -> str:
    cleaned = event_url_key(_strip_tracking_params(link))
    return re.sub(
        r"^https://(?:www\.)?lu\.ma/",
        "https://luma.com/",
        cleaned,
    )


def _expand_link_aliases(links: list[str]) -> list[str]:
    """Expands `lu.ma` / `luma.com` and tracking-stripped variants so duplicate checks catch existing rows."""
    expanded: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        if val and val not in seen:
            seen.add(val)
            expanded.append(val)

    for link in links:
        _add(link)
        clean_ver = _strip_tracking_params(link)
        _add(clean_ver)
        _add(clean_ver.rstrip("/"))
        for base in (link, clean_ver):
            lower = base.lower()
            if lower.startswith(("http://", "https://")):
                path = base.split("://", 1)[1].rstrip("/")
                _add(f"http://{path}")
                _add(f"https://{path}")
            if lower.startswith(("https://lu.ma/", "http://lu.ma/")):
                _add(re.sub(r"^https?://lu\.ma/", "https://luma.com/", base, flags=re.IGNORECASE))
            elif lower.startswith(("https://www.lu.ma/", "http://www.lu.ma/")):
                _add(re.sub(r"^https?://www\.lu\.ma/", "https://luma.com/", base, flags=re.IGNORECASE))
            elif lower.startswith(("https://luma.com/", "http://luma.com/")):
                _add(re.sub(r"^https?://luma\.com/", "https://lu.ma/", base, flags=re.IGNORECASE))
            elif lower.startswith(("https://www.luma.com/", "http://www.luma.com/")):
                _add(re.sub(r"^https?://www\.luma\.com/", "https://lu.ma/", base, flags=re.IGNORECASE))
    return expanded


_GENERIC_LINK_SEGMENTS = {
    "events", "event", "register", "registration", "tickets", "ticket",
    "details", "detail", "booking", "checkout", "overview", "agenda",
    "schedule", "meetup", "rsvp-now", "rsvp",
}


def same_event_occurrence(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """Match a dated occurrence across links using corroborating event metadata."""
    name = event_name_key(first.get("event_name"))
    date = _to_db_date(first.get("event_date"))
    if not name or not date or (name, date) != (
        event_name_key(second.get("event_name")), _to_db_date(second.get("event_date")),
    ):
        return False
    first_time, second_time = (_to_db_time(row.get("event_time")) for row in (first, second))
    timed = all(value and value != datetime.time() for value in (first_time, second_time))
    if timed and first_time != second_time:
        return False
    sources = [row.get("source_website") for row in (first, second)]
    if any(sources) and _canonical_link_key(sources[0] or "") != _canonical_link_key(sources[1] or ""):
        return False
    same_source = bool(all(sources) and _canonical_link_key(sources[0]) == _canonical_link_key(sources[1]))
    if same_source:
        tokens = [
            re.sub(r"\.(?:html?|php)$", "", unquote(urlparse(row.get("registration_link") or "").path.rstrip("/").rsplit("/", 1)[-1]).lower())
            for row in (first, second)
        ]
        if (
            tokens[0]
            and tokens[0] == tokens[1]
            and tokens[0] not in _GENERIC_LINK_SEGMENTS
            and (len(tokens[0]) >= 8 or any(ch.isdigit() for ch in tokens[0]))
        ):
            return True
    locations = [event_name_key(row.get("location")) for row in (first, second)]
    if all(locations) and locations[0] != locations[1]:
        return False
    hosts = [event_name_key(row.get("host_name")) for row in (first, second)]
    same_location = bool(locations[0] and locations[0] == locations[1])
    same_host = bool(hosts[0] and hosts[0] == hosts[1])
    return bool((timed and (same_source or same_location or same_host)) or (same_location and same_host))


def same_event_identity(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """Match partial records by source and title when their known occurrence fields agree."""
    first_link, second_link = (resolve_event_link(row.get("registration_link"), "") for row in (first, second))
    if first_link and second_link:
        if _canonical_link_key(first_link) == _canonical_link_key(second_link):
            return (first.get("source_website") or "") == (second.get("source_website") or "")
        return same_event_occurrence(first, second)
    name = event_name_key(first.get("event_name"))
    first_source, second_source = (row.get("source_website") for row in (first, second))
    if not name or name != event_name_key(second.get("event_name")) or not first_source or not second_source:
        return False
    if _canonical_link_key(first_source) != _canonical_link_key(second_source):
        return False
    for field, normalize in (("event_date", _to_db_date), ("event_time", _to_db_time), ("location", event_name_key)):
        left, right = normalize(first.get(field)), normalize(second.get(field))
        if left and right and left != right:
            return False
    return True


def _to_db_date(val: Any) -> datetime.date | None:
    """Parses common date representations into a Python date for PostgreSQL DATE storage."""
    if isinstance(val, datetime.datetime):
        return val.date()
    if isinstance(val, datetime.date):
        return val
    text = _clean_field(val)
    if not text:
        return None
    normalized = parse_date_label(text)
    for candidate in (normalized, text):
        for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
            try:
                return datetime.datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def _to_db_time(val: Any) -> datetime.time | None:
    """Parses 12h/24h time strings into a Python time for PostgreSQL TIME storage."""
    if isinstance(val, datetime.datetime):
        return val.time().replace(microsecond=0)
    if isinstance(val, datetime.time):
        return val
    text = _clean_field(val)
    if not text:
        return None
    normalized = format_time_24h(text)
    for candidate in (normalized, text):
        for fmt in ("%H:%M", "%H:%M:%S"):
            try:
                return datetime.datetime.strptime(candidate, fmt).time()
            except ValueError:
                continue
    return None


def _serialize_event_row(row: dict[str, Any]) -> dict[str, Any]:
    """Normalizes PostgreSQL DATE/TIME values into standard display strings."""
    ev_date = row.get("event_date")
    if isinstance(ev_date, datetime.datetime):
        row["event_date"] = ev_date.date().strftime("%d-%m-%Y")
    elif isinstance(ev_date, datetime.date):
        row["event_date"] = ev_date.strftime("%d-%m-%Y")

    ev_time = row.get("event_time")
    if isinstance(ev_time, datetime.time):
        row["event_time"] = ev_time.strftime("%H:%M")

    return row


def _sync_table_id_sequence(cursor: Any, table_name: str, id_column: str = "id") -> int:
    """
    Aligns a table's SERIAL sequence to `COALESCE(MAX(id), 0)` so the next inserted
    row gets `1` when the table is empty or `MAX(id) + 1` when rows already exist.
    """
    cursor.execute(
        sql.SQL(
            """
            SELECT pg_get_serial_sequence(%s, %s) AS seq_name,
                   COALESCE(MAX({col}), 0) AS max_id
            FROM {tbl}
            """
        ).format(col=sql.Identifier(id_column), tbl=sql.Identifier(table_name)),
        (table_name, id_column),
    )
    row = cursor.fetchone()
    if isinstance(row, dict):
        seq_name = row["seq_name"]
        max_id = int(row["max_id"] or 0)
    else:
        seq_name = row[0]
        max_id = int(row[1] or 0)

    if seq_name:
        if max_id <= 0:
            cursor.execute("SELECT setval(%s, 1, false)", (seq_name,))
        else:
            cursor.execute("SELECT setval(%s, %s, true)", (seq_name, max_id))
    return max_id


def sync_events_id_sequence(cur: Any | None = None) -> int:
    """
    Aligns `events_id_seq` to `COALESCE(MAX(id), 0)` so the next inserted row
    gets `1` when `events` is empty or `MAX(id) + 1` when rows already exist.
    """
    if cur is not None:
        return _sync_table_id_sequence(cur, "events")
    with get_cursor() as own_cur:
        return _sync_table_id_sequence(own_cur, "events")


def sync_calenders_id_sequence(cur: Any | None = None) -> int:
    """
    Aligns `calenders_id_seq` to `COALESCE(MAX(id), 0)` so the next inserted row
    gets `1` when `calenders` is empty or `MAX(id) + 1` when rows already exist.
    """
    if cur is not None:
        return _sync_table_id_sequence(cur, "calenders")
    with get_cursor() as own_cur:
        return _sync_table_id_sequence(own_cur, "calenders")


def ensure_calenders_table(cur: Any | None = None) -> None:
    """Creates the `calenders` table and unique link index if they do not exist yet."""
    ddl = """
        CREATE TABLE IF NOT EXISTS calenders (
            id            SERIAL PRIMARY KEY,
            calender_name TEXT   NOT NULL,
            calender_link TEXT   NOT NULL UNIQUE
        );

        CREATE UNIQUE INDEX IF NOT EXISTS uq_calenders_calender_link
            ON calenders (calender_link)
            WHERE calender_link IS NOT NULL AND calender_link <> '';
    """
    if cur is not None:
        cur.execute(ddl)
        return
    with get_cursor() as own_cur:
        own_cur.execute(ddl)


def resequence_event_ids() -> int:
    """
    Renumbers existing `events.id` values consecutively starting at 1 (preserving ID order)
    and resets `events_id_seq` to the resulting row count.
    """
    with get_cursor() as cur:
        cur.execute("LOCK TABLE events IN ACCESS EXCLUSIVE MODE")
        cur.execute("SELECT COUNT(*), COALESCE(MIN(id), 0), COALESCE(MAX(id), 0) FROM events")
        total, min_id, max_id = (int(x) for x in cur.fetchone())
        if total > 0 and not (min_id == 1 and max_id == total):
            cur.execute(
                """
                WITH ranked AS (
                    SELECT id, ROW_NUMBER() OVER (ORDER BY id ASC) AS new_id
                    FROM events
                )
                UPDATE events e
                SET id = -r.new_id
                FROM ranked r
                WHERE e.id = r.id
                """
            )
            cur.execute("UPDATE events SET id = -id WHERE id < 0")
        return sync_events_id_sequence(cur)


_ERROR_EVENT_INFO_PATTERN = (
    r"(?:^|[\r\n](?:Page Title:\s*|##\s*))(?:Page Title:\s*|##\s*)?(?:(?:HTTP|Error)\s+)?"
    r"(?:(?:404|410)(?:\s*$|[\r\n]|\s*[:|–—/-]|\s+(?:page\s+)?(?:not found|gone|error))|"
    r"403(?:\s*$|[\r\n]|\s*[:|–—/-]|\s+(?:forbidden|access denied|error))|"
    r"429(?:\s*$|[\r\n]|\s*[:|–—/-]|\s+(?:too many requests|rate limit(?:ed)?|error))|"
    r"5[0-9]{2}(?:\s*$|[\r\n]|\s*[:|–—/-]|\s+(?:internal\s+)?(?:server error|bad gateway|service unavailable|gateway timeout|error))|"
    r"page not found|event not found|access denied|service unavailable|internal server error)"
    r"(?:\s|[\r\n]|$)"
)
_INCOMPLETE_EVENT_INFO_SQL = (
    "(event_information IS NULL "
    "OR BTRIM(event_information) = '' "
    "OR STRPOS(LOWER(event_information), 'no additional sections extracted.') > 0 "
    "OR POSITION('## ' IN event_information) = 0 "
    "OR SUBSTRING(event_information FROM 1 FOR 18) = ('## Source listing' || CHR(10)) "
    f"OR event_information ~* '{_ERROR_EVENT_INFO_PATTERN}')"
)
_ENRICHABLE_FIELDS = (
    "event_date", "event_time", "event_name", "host_name", "host_link", "registration_status", "location", "region",
)
_CORE_PENDING_FIELDS = ("event_date", "event_name")
_DETAIL_BACKFILL_FIELDS = ("event_date", "event_time", "event_name", "host_name", "host_link", "registration_status", "location")
_REPAIR_LINK_SQL = (
    "(registration_link IS NULL OR registration_link !~* '^https?://[^/?#[:space:]]+' "
    "OR registration_link ~ '[[:space:]]' OR registration_link = source_website)"
)
_STORED_ERROR_PATTERN = (
    rf"{SOFT_ERROR_PATTERN}|{_ERROR_EVENT_INFO_PATTERN}|"
    r"(?:^|[\r\n])(?:something went wrong|please try again later|server error|an error occurred|access denied|"
    r"forbidden|page not found|event not found|internal server error|service unavailable|bad gateway|gateway timeout)[.!]?(?:$|[\r\n])"
)
_PENDING_ENRICHMENT_SQL = "(" + " OR ".join((
    _INCOMPLETE_EVENT_INFO_SQL,
    f"event_information ~* '{_STORED_ERROR_PATTERN}'",
    _REPAIR_LINK_SQL,
    *(f"{field} IS NULL" for field in _CORE_PENDING_FIELDS),
)) + ")"


def _normalized_event_value(field: str, value: Any) -> Any:
    if field == "event_date":
        return _to_db_date(value)
    if field == "event_time":
        return _to_db_time(value)
    value = _clean_field(value)
    if field == "event_name" and not is_event_name(value):
        return None
    if field in ("registration_link", "host_link"):
        resolve = resolve_event_detail_link if field == "registration_link" else resolve_event_link
        value = resolve(value, "")
        if field == "registration_link" and value:
            if _INTERNAL_LUMA_PATH_RE.search(urlparse(value).path):
                return None
            value = _strip_tracking_params(value)
    return value


def _needs_enrichment(row: dict[str, Any]) -> bool:
    reg_link = _normalized_event_value("registration_link", row.get("registration_link"))
    source = _normalized_event_value("registration_link", row.get("source_website"))
    return (
        _is_incomplete_event_information(row.get("event_information"))
        or not reg_link
        or (source is not None and _canonical_link_key(reg_link) == _canonical_link_key(source))
        or any(row.get(field) is None for field in _CORE_PENDING_FIELDS)
    )

_UPSERT_EVENT_CONFLICT_SQL = f"""
    ON CONFLICT (registration_link, (COALESCE(source_website, '')))
    DO UPDATE SET
        event_date = COALESCE(events.event_date, EXCLUDED.event_date),
        event_time = COALESCE(events.event_time, EXCLUDED.event_time),
        event_name = COALESCE(NULLIF(BTRIM(events.event_name), ''), EXCLUDED.event_name),
        host_name = COALESCE(NULLIF(BTRIM(events.host_name), ''), EXCLUDED.host_name),
        host_link = COALESCE(NULLIF(BTRIM(events.host_link), ''), EXCLUDED.host_link),
        registration_status = COALESCE(NULLIF(BTRIM(events.registration_status), ''), EXCLUDED.registration_status),
        location = COALESCE(NULLIF(BTRIM(events.location), ''), EXCLUDED.location),
        region = COALESCE(NULLIF(BTRIM(events.region), ''), EXCLUDED.region),
        source_website = COALESCE(NULLIF(BTRIM(events.source_website), ''), EXCLUDED.source_website),
        event_information = CASE
            WHEN events.event_information IS NULL
              OR BTRIM(events.event_information) = ''
              OR STRPOS(LOWER(events.event_information), 'no additional sections extracted.') > 0
              OR POSITION('## ' IN events.event_information) = 0
              OR SUBSTRING(events.event_information FROM 1 FOR 18) = ('## Source listing' || CHR(10))
              OR events.event_information ~* '{_ERROR_EVENT_INFO_PATTERN}'
            THEN COALESCE(NULLIF(BTRIM(EXCLUDED.event_information), ''), events.event_information)
            ELSE events.event_information
        END
"""


def _is_incomplete_event_information(val: Any) -> bool:
    """Returns True when stored `event_information` is missing, blank, or only an empty shell."""
    if val is None:
        return True
    text = str(val).strip()
    if not text:
        return True
    if "no additional sections extracted." in text.lower():
        return True
    if text.startswith("## Source listing\n"):
        return True
    return "## " not in text or bool(re.search(_ERROR_EVENT_INFO_PATTERN, text, re.IGNORECASE)) or is_error_only_information(text)


def insert_events_batch(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Upsert events and queue enrichment. An optional submitted_url attributes new inserts."""
    if not records:
        return {
            "inserted_count": 0,
            "updated_count": 0,
            "duplicate_count": 0,
            "in_batch_duplicate_count": 0,
            "inserted_ids": [],
            "inserted_events": [],
            "inserted_count_by_submitted_url": {},
            "updated_ids": [],
            "existing_incomplete_ids": [],
            "matched_ids": [],
            "enrichment_targets": [],
            "skipped_no_link_count": 0,
            "skipped_no_date_count": 0,
            "failed_events": [],
        }

    incoming: list[dict[str, Any]] = []
    submitted_url_by_record: dict[int, str] = {}
    in_batch_duplicate_count = 0
    failed_events: list[dict[str, str]] = []

    for rec in records:
        normalized = {field: _normalized_event_value(field, rec.get(field)) for field in EVENT_COLUMNS[1:]}
        if not (normalized["event_name"] or normalized["registration_link"]):
            failed_events.append({
                "event_name": "(unknown)", "registration_link": "", "reason": "unidentifiable_event",
                "error": "No event name or public event URL was available.",
            })
            continue
        incoming.append(normalized)
        if submitted_url := rec.get("submitted_url"):
            submitted_url_by_record[id(normalized)] = submitted_url

    incoming_by_key: dict[tuple[str, str], tuple[Any, ...]] = {}
    unique_records: list[dict[str, Any]] = []
    by_link: dict[tuple[str, str], dict[str, Any]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    # Consider the best-identified occurrences first so a sparse row cannot join two dates.
    incoming.sort(key=lambda row: (bool(row["event_date"]), bool(row["registration_link"])), reverse=True)
    for row in incoming:
        name = event_name_key(row["event_name"])
        link = row["registration_link"]
        key = (_canonical_link_key(link), row["source_website"] or "") if link else None
        matches = [by_link[key]] if key in by_link else [
            item for item in by_name.get(name, []) if same_event_identity(item, row)
        ]
        if len(matches) > 1:
            failed_events.append({
                "event_name": row["event_name"] or "(unknown)", "registration_link": link or "",
                "reason": "ambiguous_event", "error": "Multiple extracted occurrences match the incomplete event.",
            })
            continue
        if matches:
            item = matches[0]
            for field, value in row.items():
                if item[field] is None:
                    item[field] = value
            if key:
                by_link[key] = item
            in_batch_duplicate_count += 1
        else:
            if key:
                by_link[key] = row
            if name:
                by_name.setdefault(name, []).append(row)
            unique_records.append(row)

    all_links = [row["registration_link"] for row in unique_records if row["registration_link"]]
    link_sources = list({row["source_website"] or "" for row in unique_records if row["registration_link"]})
    submitted_url_by_key: dict[tuple[str, str], str] = {}
    for index, row in enumerate(unique_records):
        link = row["registration_link"]
        key = (_canonical_link_key(link) if link else f"partial:{index}", row["source_website"] or "")
        incoming_by_key[key] = tuple(row[field] for field in EVENT_COLUMNS[1:])
        if submitted_url := submitted_url_by_record.get(id(row)):
            submitted_url_by_key[key] = submitted_url

    inserted_ids: list[int] = []
    inserted_events: list[dict[str, Any]] = []
    inserted_count_by_submitted_url: dict[str, int] = {}
    updated_ids: list[int] = []
    matched_ids: list[int] = []
    existing_incomplete_ids: list[int] = []
    enrichment_targets: list[dict[str, Any]] = []

    insert_cols = (
        "(event_date, event_time, event_name, host_name, host_link, registration_status, "
        "location, region, registration_link, source_website, event_information)"
    )
    select_cols = (
        "id, event_date, event_time, event_name, host_name, host_link, registration_status, "
        "location, region, registration_link, source_website, event_information"
    )

    if incoming_by_key:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                # Serialize writes so duplicate filtering, sequence sync, and upsert stay gapless.
                cur.execute("LOCK TABLE events IN SHARE ROW EXCLUSIVE MODE")

                lookup_links = _expand_link_aliases(all_links)
                lookup_sources = list({*link_sources, *_expand_link_aliases([s for s in link_sources if s])})
                cur.execute(
                    f"""
                    SELECT {select_cols}
                    FROM events
                    WHERE (COALESCE(source_website, '') = ANY(%s) OR RTRIM(COALESCE(source_website, ''), '/') = ANY(%s))
                      AND (registration_link = ANY(%s) OR RTRIM(registration_link, '/') = ANY(%s))
                    ORDER BY id ASC
                    """,
                    (lookup_sources, lookup_sources, lookup_links, lookup_links),
                )
                existing_by_key: dict[tuple[str, str], dict[str, Any]] = {}
                for r in cur.fetchall():
                    row_dict = dict(r)
                    row_source = row_dict["source_website"] or ""
                    canon_reg = _canonical_link_key(row_dict.get("registration_link") or "")
                    for candidate_src in (row_source, row_source.rstrip("/")):
                        key = (canon_reg, candidate_src)
                        if key in incoming_by_key:
                            existing_by_key.setdefault(key, row_dict)
                            break

                # Old inferred links can differ from the URL now observed on the listing.
                unmatched = {key: row for key, row in incoming_by_key.items() if key not in existing_by_key}
                ambiguous_keys: set[tuple[str, str]] = set()
                if unmatched:
                    cur.execute(
                        f"SELECT {select_cols} FROM events WHERE event_date = ANY(%s) OR source_website = ANY(%s)",
                        (list({row[0] for row in unmatched.values() if row[0]}),
                         _expand_link_aliases(list({row[9] for row in unmatched.values() if row[9]}))),
                    )
                    by_occurrence: dict[str, list[dict[str, Any]]] = {}
                    for existing in cur.fetchall():
                        name = event_name_key(existing["event_name"])
                        by_occurrence.setdefault(name, []).append(dict(existing))
                    unique_matches: dict[tuple[str, str], dict[str, Any]] = {}
                    claims: dict[int, int] = {}
                    for key, row in unmatched.items():
                        incoming = dict(zip(EVENT_COLUMNS[1:], row))
                        matches = [
                            existing for existing in by_occurrence.get(event_name_key(row[2]), [])
                            if same_event_identity(existing, incoming)
                        ]
                        if len(matches) == 1:
                            match = matches[0]
                            unique_matches[key] = match
                            claims[match["id"]] = claims.get(match["id"], 0) + 1
                        elif matches:
                            ambiguous_keys.add(key)
                            failed_events.append({
                                "event_name": row[2] or "(unknown)", "registration_link": row[8] or "",
                                "reason": "db_upsert_error", "error": "Multiple existing rows match this event occurrence.",
                            })
                    existing_by_key.update({key: row for key, row in unique_matches.items() if claims[row["id"]] == 1})

                # Backfill NULL/empty metadata (including incomplete event_information if provided)
                # on existing rows matched via canonical or lu.ma/luma.com alias keys.
                updated_existing_by_id: dict[int, dict[str, Any]] = {}
                link_review_ids: set[int] = set()
                for link_key, existing_row in existing_by_key.items():
                    inc = incoming_by_key.get(link_key)
                    if not inc:
                        continue
                    prior_link = _normalized_event_value("registration_link", existing_row["registration_link"])
                    needs_info_fill = (
                        _is_incomplete_event_information(existing_row.get("event_information"))
                        and not _is_incomplete_event_information(inc[10])
                    )
                    if (
                        inc[8]
                        and prior_link
                        and _canonical_link_key(inc[8]) != _canonical_link_key(prior_link)
                        and _is_incomplete_event_information(existing_row.get("event_information"))
                    ):
                        link_review_ids.add(int(existing_row["id"]))
                    has_meta_fill = any(
                        [
                            existing_row.get("event_time") is None and inc[1] is not None,
                            existing_row.get("event_date") is None and inc[0] is not None,
                            not _clean_field(existing_row.get("event_name")) and bool(inc[2]),
                            not _clean_field(existing_row.get("registration_link")) and bool(inc[8]),
                            not _clean_field(existing_row.get("host_name")) and bool(inc[3]),
                            not _clean_field(existing_row.get("host_link")) and bool(inc[4]),
                            not _clean_field(existing_row.get("registration_status")) and bool(inc[5]),
                            not _clean_field(existing_row.get("location")) and bool(inc[6]),
                            not _clean_field(existing_row.get("region")) and bool(inc[7]),
                            not _clean_field(existing_row.get("source_website")) and bool(inc[9]),
                        ]
                    )
                    if not (needs_info_fill or has_meta_fill):
                        continue

                    rid = int(existing_row["id"])
                    cur.execute(
                        f"""
                        UPDATE events
                        SET event_date = COALESCE(event_date, %s),
                            event_time = COALESCE(event_time, %s),
                            event_name = COALESCE(NULLIF(BTRIM(event_name), ''), %s),
                            host_name = COALESCE(NULLIF(BTRIM(host_name), ''), %s),
                            host_link = COALESCE(NULLIF(BTRIM(host_link), ''), %s),
                            registration_status = COALESCE(NULLIF(BTRIM(registration_status), ''), %s),
                            location = COALESCE(NULLIF(BTRIM(location), ''), %s),
                            region = COALESCE(NULLIF(BTRIM(region), ''), %s),
                            registration_link = COALESCE(NULLIF(BTRIM(registration_link), ''), %s),
                            source_website = COALESCE(NULLIF(BTRIM(source_website), ''), %s),
                            event_information = CASE
                                WHEN %s THEN COALESCE(NULLIF(BTRIM(%s), ''), event_information)
                                ELSE event_information
                            END
                        WHERE id = %s
                        RETURNING {select_cols}
                        """,
                        (
                            inc[0], inc[1], inc[2], inc[3], inc[4], inc[5], inc[6], inc[7], inc[8], inc[9],
                            needs_info_fill, inc[10], rid,
                        ),
                    )
                    updated_rec = cur.fetchone()
                    if updated_rec:
                        updated_existing_by_id[rid] = dict(updated_rec)
                        if needs_info_fill:
                            updated_ids.append(rid)

                existing_keys = set(existing_by_key) | ambiguous_keys
                new_rows = [
                    (row, submitted_url_by_key.get(key))
                    for key, row in incoming_by_key.items() if key not in existing_keys
                ]

                upserted_rows: list[dict[str, Any]] = []
                upsert_sql = f"""
                    INSERT INTO events {insert_cols}
                    VALUES %s
                    {_UPSERT_EVENT_CONFLICT_SQL}
                    RETURNING {select_cols}, (xmax = 0) AS was_inserted
                """
                if new_rows:
                    sync_events_id_sequence(cur)
                    cur.execute("SAVEPOINT sp_batch_insert")
                    try:
                        upserted_rows = [
                            dict(r)
                            for r in execute_values(
                                cur,
                                upsert_sql,
                                [row for row, _ in new_rows],
                                fetch=True,
                            )
                        ]
                        cur.execute("RELEASE SAVEPOINT sp_batch_insert")
                        if submitted_url_by_key:
                            # Returned inserts retain their input values, including the page URL.
                            # Keep the submitted URL separately when several sources reach that page.
                            submitted_urls_by_values: dict[tuple[Any, ...], deque[str | None]] = defaultdict(deque)
                            for row, submitted_url in new_rows:
                                submitted_urls_by_values[row].append(submitted_url)
                            for row in upserted_rows:
                                if row.get("was_inserted"):
                                    values = tuple(row[field] for field in EVENT_COLUMNS[1:])
                                    row["submitted_url"] = submitted_urls_by_values[values].popleft()
                    except PsycopgError as batch_exc:
                        cur.execute("ROLLBACK TO SAVEPOINT sp_batch_insert")
                        logger.warning(
                            "Batch upsert failed (%s); retrying %s row(s) individually to isolate errors.",
                            batch_exc,
                            len(new_rows),
                        )
                        single_sql = upsert_sql.replace("VALUES %s", "VALUES %s")
                        for row_item, submitted_url in new_rows:
                            cur.execute("SAVEPOINT sp_single_row")
                            try:
                                sync_events_id_sequence(cur)
                                res = execute_values(cur, single_sql, [row_item], fetch=True)
                                for rec_out in res:
                                    upserted_rows.append({**rec_out, "submitted_url": submitted_url})
                                cur.execute("RELEASE SAVEPOINT sp_single_row")
                            except PsycopgError as row_exc:
                                cur.execute("ROLLBACK TO SAVEPOINT sp_single_row")
                                err_msg = str(row_exc).strip().splitlines()[0]
                                logger.error(
                                    "DB upsert failed for event %r (%s): %s",
                                    row_item[2],
                                    row_item[8],
                                    err_msg,
                                )
                                failed_events.append(
                                    {
                                        "event_name": str(row_item[2] or row_item[8]),
                                        "registration_link": str(row_item[8] or ""),
                                        "reason": "db_upsert_error",
                                        "error": err_msg,
                                    }
                                )

                    for r in upserted_rows:
                        rid = int(r["id"])
                        if r.get("was_inserted"):
                            inserted_ids.append(rid)
                            inserted_events.append(_serialize_event_row({column: r[column] for column in EVENT_COLUMNS}))
                            if submitted_url := r.get("submitted_url"):
                                inserted_count_by_submitted_url[submitted_url] = (
                                    inserted_count_by_submitted_url.get(submitted_url, 0) + 1
                                )
                        elif rid not in updated_ids:
                            updated_ids.append(rid)

                merged_by_id: dict[int, dict[str, Any]] = {}
                for r in existing_by_key.values():
                    merged_by_id[int(r["id"])] = r
                for rid, r in updated_existing_by_id.items():
                    merged_by_id[rid] = r
                for r in upserted_rows:
                    merged_by_id[int(r["id"])] = r

                inserted_id_set = set(inserted_ids)
                matched_rows = [merged_by_id[k] for k in sorted(merged_by_id)]
                skipped_no_link_count = 0
                for row in matched_rows:
                    rid = int(row["id"])
                    matched_ids.append(rid)
                    reg_link = _normalized_event_value("registration_link", row.get("registration_link"))
                    if not reg_link and not (row.get("source_website") and row.get("event_name")):
                        if _is_incomplete_event_information(row.get("event_information")):
                            skipped_no_link_count += 1
                        continue
                    if _needs_enrichment(row) or int(row["id"]) in link_review_ids:
                        if rid not in inserted_id_set and _is_incomplete_event_information(row.get("event_information")):
                            existing_incomplete_ids.append(rid)
                        enrichment_targets.append(
                            {
                                "id": rid,
                                "event_name": row["event_name"] or "",
                                "registration_link": row["registration_link"],
                                "is_new": rid in inserted_id_set,
                            }
                        )
    else:
        skipped_no_link_count = 0

    inserted_count = len(inserted_ids)
    db_failed_count = sum(1 for item in failed_events if item.get("reason") == "db_upsert_error")
    duplicate_count = max(0, len(incoming_by_key) - inserted_count - len(updated_ids) - db_failed_count)

    return {
        "inserted_count": inserted_count,
        "updated_count": len(updated_ids),
        "duplicate_count": duplicate_count,
        "in_batch_duplicate_count": in_batch_duplicate_count,
        "inserted_ids": inserted_ids,
        "inserted_events": inserted_events,
        "inserted_count_by_submitted_url": inserted_count_by_submitted_url,
        "updated_ids": updated_ids,
        "existing_incomplete_ids": existing_incomplete_ids,
        "matched_ids": matched_ids,
        "enrichment_targets": enrichment_targets,
        "skipped_no_link_count": skipped_no_link_count,
        "skipped_no_date_count": 0,
        "failed_events": failed_events,
    }


def get_events_pending_enrichment(event_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """Fetch requested events or find incomplete events for a background retry."""
    columns = ", ".join(EVENT_COLUMNS)
    with get_cursor(dict_cursor=True) as cur:
        if event_ids is not None:
            if not event_ids:
                return []
            cur.execute(
                f"""
                SELECT {columns}
                FROM events
                WHERE id = ANY(%s)
                ORDER BY id ASC
                """,
                (event_ids,),
            )
        else:
            cur.execute(
                f"""
                SELECT {columns}
                FROM events
                WHERE {_PENDING_ENRICHMENT_SQL}
                ORDER BY id ASC
                """
            )
        return [dict(r) for r in cur.fetchall()]


def clear_unusable_event_information(event_ids: list[int]) -> None:
    """Clear provisional details and error placeholders after the last attempt."""
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE events
            SET event_information = NULL
            WHERE id = ANY(%s)
              AND event_information IS NOT NULL
              AND (
                  BTRIM(event_information) = ''
                  OR LOWER(BTRIM(event_information)) = 'no additional sections extracted.'
                  OR BTRIM(event_information) ~* %s
                  OR (
                      BTRIM(event_information) ~ %s
                      AND BTRIM(event_information) !~ %s
                  )
              )
            """,
            (event_ids, r"^(?:Page Title|Could not fetch):[^\r\n]*$",
             r"^## Source listing[\r\n]", r"[\r\n]## "),
        )
        cur.execute("SELECT id, event_information FROM events WHERE id = ANY(%s) AND event_information ~* %s FOR UPDATE",
                    (event_ids, _STORED_ERROR_PATTERN))
        invalid_ids = [event_id for event_id, info in cur.fetchall() if is_error_only_information(info)]
        if invalid_ids:
            cur.execute("UPDATE events SET event_information = NULL WHERE id = ANY(%s)", (invalid_ids,))


def update_event_information(
    event_id: int, event_information: str | None, *, old_link: str | None = None, recovered_link: str | None = None,
    fields: dict[str, Any] | None = None, clear_invalid_link: bool = False,
) -> bool:
    """Fill missing event fields by ID and replace a stale link only after checking ownership."""
    assignments: list[str] = []
    improvements: list[str] = []
    params: list[Any] = []
    for field in _ENRICHABLE_FIELDS:
        value = _normalized_event_value(field, (fields or {}).get(field))
        if value is None:
            continue
        assignments.append(f"{field} = COALESCE({field}, %s)")
        improvements.append(f"{field} IS NULL")
        params.append(value)
    valid_information = not _is_incomplete_event_information(event_information)
    valid_source_information = (event_information and event_information.startswith("## Source listing\n")
                                and not is_error_only_information(event_information))
    link_change = recovered_link is not None or (clear_invalid_link and old_link is not None)
    if recovered_link is not None:
        recovered_link = _normalized_event_value("registration_link", recovered_link)
        if recovered_link is None:
            return False
    if link_change:
        assignments.append("registration_link = %s")
        improvements.append("registration_link IS DISTINCT FROM %s")
        params.append(recovered_link)
    if not assignments and not (valid_information or valid_source_information):
        return False
    with get_cursor() as cur:
        if recovered_link is not None:
            # Use the same lock as batch insertion to serialize claims within a source.
            cur.execute("LOCK TABLE events IN SHARE ROW EXCLUSIVE MODE")
            aliases = _expand_link_aliases([recovered_link.rstrip("/")])
            cur.execute(
                """
                SELECT 1
                FROM events AS other
                JOIN events AS target ON target.id = %s
                WHERE other.id <> target.id
                  AND COALESCE(other.source_website, '') = COALESCE(target.source_website, '')
                  AND RTRIM(other.registration_link, '/') = ANY(%s)
                LIMIT 1
                """,
                (event_id, aliases),
            )
            if cur.fetchone():
                return False
        if valid_information or valid_source_information:
            # Keep meaningful content even if a legacy page also saved an error banner.
            cur.execute("SELECT event_information FROM events WHERE id = %s AND event_information ~* %s FOR UPDATE",
                        (event_id, _STORED_ERROR_PATTERN))
            prior = cur.fetchone()
            needs_content = _INCOMPLETE_EVENT_INFO_SQL if valid_information else "event_information IS NULL"
            if prior:
                needs_content = "TRUE" if is_error_only_information(prior[0]) else "FALSE"
            assignments.append(f"event_information = CASE WHEN {needs_content} THEN %s ELSE event_information END")
            improvements.append(needs_content)
            params.append(event_information)
        params.append(event_id)
        link_guard = ""
        if link_change:
            link_guard = " AND registration_link IS NOT DISTINCT FROM %s"
            params.extend((old_link, recovered_link))
        cur.execute(
            f"""
            UPDATE events
            SET {', '.join(assignments)}
            WHERE id = %s{link_guard} AND ({' OR '.join(improvements)})
            """,
            params,
        )
        return cur.rowcount > 0


def get_events_by_ids(event_ids: list[int]) -> list[dict[str, Any]]:
    """Fetches full event rows for a specific list of event IDs."""
    if not event_ids:
        return []
    cols = ", ".join(EVENT_COLUMNS)
    with get_cursor(dict_cursor=True) as cur:
        cur.execute(
            f"SELECT {cols} FROM events WHERE id = ANY(%s) ORDER BY id ASC",
            (event_ids,),
        )
        return [_serialize_event_row(dict(r)) for r in cur.fetchall()]


def list_events(
    limit: int = 500,
    source_website: str | None = None,
) -> list[dict[str, Any]]:
    """Fetches stored events from PostgreSQL ordered most-recent first or filtered by source."""
    cols = ", ".join(EVENT_COLUMNS)
    with get_cursor(dict_cursor=True) as cur:
        if source_website:
            cur.execute(
                f"""
                SELECT {cols}
                FROM events
                WHERE source_website = %s
                ORDER BY id ASC
                LIMIT %s
                """,
                (source_website, limit),
            )
        else:
            cur.execute(
                f"""
                SELECT {cols}
                FROM events
                ORDER BY id DESC
                LIMIT %s
                """,
                (limit,),
            )
        return [_serialize_event_row(dict(r)) for r in cur.fetchall()]


def count_events() -> int:
    """Returns total number of rows currently stored in `events`."""
    with get_cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM events")
        return int(cur.fetchone()[0])


def insert_calenders_batch(records: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Ensures the `calenders` table exists when calendars are found and batch-inserts
    unique `(calender_name, calender_link)` rows without burning sequence IDs on duplicates.
    """
    if not records:
        return {
            "found_count": 0,
            "inserted_count": 0,
            "duplicate_count": 0,
            "inserted_ids": [],
            "matched_ids": [],
            "calenders": [],
        }

    with_link_rows: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    all_links: list[str] = []

    for rec in records:
        cal_link = _clean_field(rec.get("calender_link") or rec.get("link"))
        cal_name = _clean_field(rec.get("calender_name") or rec.get("name"))
        if not cal_link or not cal_name:
            continue
        cal_link = _strip_tracking_params(cal_link)
        if len(cal_link) > 10:
            cal_link = cal_link.rstrip("/")
        canon_key = _canonical_link_key(cal_link)
        if canon_key in seen_keys:
            continue
        seen_keys.add(canon_key)
        all_links.append(cal_link)
        with_link_rows.append((cal_name, cal_link))

    if not with_link_rows:
        return {
            "found_count": 0,
            "inserted_count": 0,
            "duplicate_count": 0,
            "inserted_ids": [],
            "matched_ids": [],
            "calenders": [],
        }

    inserted_ids: list[int] = []
    matched_rows: list[dict[str, Any]] = []

    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            ensure_calenders_table(cur)
            cur.execute("LOCK TABLE calenders IN SHARE ROW EXCLUSIVE MODE")

            lookup_links = _expand_link_aliases(all_links)
            cur.execute(
                """
                SELECT id, calender_name, calender_link
                FROM calenders
                WHERE calender_link = ANY(%s)
                   OR RTRIM(calender_link, '/') = ANY(%s)
                ORDER BY id ASC
                """,
                (lookup_links, lookup_links),
            )
            existing_rows = [dict(r) for r in cur.fetchall()]
            existing_keys = {
                _canonical_link_key(r["calender_link"])
                for r in existing_rows
                if r.get("calender_link")
            }

            new_rows = [
                row for link, row in zip(all_links, with_link_rows)
                if _canonical_link_key(link) not in existing_keys
            ]

            inserted_rows: list[dict[str, Any]] = []
            if new_rows:
                sync_calenders_id_sequence(cur)
                inserted_rows = [
                    dict(r)
                    for r in execute_values(
                        cur,
                        """
                        INSERT INTO calenders (calender_name, calender_link)
                        VALUES %s
                        ON CONFLICT (calender_link)
                        WHERE calender_link IS NOT NULL AND calender_link <> ''
                        DO NOTHING
                        RETURNING id, calender_name, calender_link
                        """,
                        new_rows,
                        fetch=True,
                    )
                ]
                inserted_ids.extend(int(r["id"]) for r in inserted_rows)

            matched_rows = sorted(
                existing_rows + inserted_rows,
                key=lambda r: int(r["id"]),
            )

    inserted_count = len(inserted_ids)
    duplicate_count = max(0, len(with_link_rows) - inserted_count)

    return {
        "found_count": len(with_link_rows),
        "inserted_count": inserted_count,
        "duplicate_count": duplicate_count,
        "inserted_ids": inserted_ids,
        "matched_ids": [int(r["id"]) for r in matched_rows],
        "calenders": matched_rows,
    }


def list_calenders(limit: int = 500) -> list[dict[str, Any]]:
    """Returns stored rows from `calenders` (or [] if the table does not exist yet)."""
    with get_cursor(dict_cursor=True) as cur:
        cur.execute("SELECT to_regclass('calenders') AS tbl")
        row = cur.fetchone()
        if not row or not row.get("tbl"):
            return []
        cur.execute(
            """
            SELECT id, calender_name, calender_link
            FROM calenders
            ORDER BY id ASC
            LIMIT %s
            """,
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]
