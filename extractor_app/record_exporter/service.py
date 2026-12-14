"""Record-Exporter enrichment service: scrapes detail URLs and updates `events.event_information` by ID."""

from __future__ import annotations

import asyncio
from datetime import time
import re
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit, urlunsplit

from app.config import MAX_LISTING_PAGES
from app.data_extractor.event_identity import event_name_key, event_url_key, resolve_event_detail_link, resolve_event_link
from app.data_extractor.fetcher import next_listing_page
from app.data_extractor.instruction_parser import build_unified_event_plan
from app.data_extractor.service import _extract_listing_pages, _parse_fetch_metadata, map_row_to_db_record
from app.db.repository import (
    _DETAIL_BACKFILL_FIELDS,
    _is_incomplete_event_information,
    _to_db_date,
    _to_db_time,
    _ENRICHABLE_FIELDS,
    clear_unusable_event_information,
    get_events_pending_enrichment,
    same_event_identity,
    update_event_information,
)
from app.record_exporter.content_quality import has_meaningful_details
from app.record_exporter.page_scraper import EventPageDetails, fetch_many_page_details, format_event_information
from app.schemas import PageDetails
from app.utils.logger import logger


def _source_event_links(source_url: str) -> list[tuple[dict[str, Any], set[str], int]]:
    """Read paginated listings and identify public detail routes published by their cards."""
    plan = build_unified_event_plan("Events")
    records = []
    observed_routes: dict[tuple[str, str], set[str]] = {}
    linkless_rows: list[tuple[dict[str, Any], dict[str, str]]] = []
    visited: set[str] = set()
    source_host = urlsplit(source_url).netloc.lower()
    url: str | None = source_url
    while url and url not in visited and len(visited) < MAX_LISTING_PAGES:
        visited.add(url)
        pages, _ = _extract_listing_pages([url], plan, None, force_render=(url == source_url), paginate_api=True)
        next_url = None
        for html, rows, _, _ in reversed(pages[url]):
            for row in rows:
                record = map_row_to_db_record(row, plan)
                record["source_website"] = source_url
                raw_identifiers = row.data.get("__event_identifiers__", [])
                identifiers = {value.split(":", 1)[1] for value in raw_identifiers}
                description = row.data.get("__event_description__")
                if description and has_meaningful_details([("Source listing", description)], expected_name=record["event_name"] or ""):
                    record["event_information"] = f"## Source listing\n{description}"
                if record["event_name"] or record["registration_link"]:
                    records.append((record, identifiers, row.data.get("__link_priority__", 1)))
                alternate = row.data.get("__observed_event_link__")
                if alternate and alternate != record["registration_link"]:
                    records.append(({**record, "registration_link": alternate}, identifiers, 1))
                route_tokens = {}
                for kind in ("slug", "id"):
                    tokens = {value.split(":", 1)[1] for value in raw_identifiers
                              if re.fullmatch(rf"{kind}:[a-zA-Z0-9_-]+", value)}
                    if len(tokens) == 1:
                        route_tokens[kind] = tokens.pop()
                if not route_tokens:
                    continue
                if not (record["registration_link"] or alternate):
                    linkless_rows.append((record, route_tokens))
                for link in (record["registration_link"], alternate):
                    if not link:
                        continue
                    parts = urlsplit(link)
                    if parts.netloc.lower() != source_host:
                        continue
                    parent, _, last_segment = parts.path.rstrip("/").rpartition("/")
                    for kind, token in route_tokens.items():
                        if last_segment == token:
                            route = urlunsplit((parts.scheme, parts.netloc, parent + "/", "", ""))
                            observed_routes.setdefault((kind, route), set()).add(token)
            base_url = _parse_fetch_metadata(html).get("final_url") or url
            next_url = next_url or next_listing_page(html, base_url)
        url = next_url
    routes_by_kind = {
        kind: [route for (route_kind, route), tokens in observed_routes.items() if route_kind == kind and len(tokens) >= 2]
        for kind in ("slug", "id")
    }
    for record, route_tokens in linkless_rows:
        for kind, token in route_tokens.items():
            routes = routes_by_kind[kind]
            if len(routes) == 1 and (candidate := resolve_event_detail_link(routes[0] + token, "")):
                record["detail_candidate"] = candidate
                break
    return records


def _match_source_event(
    event: dict[str, Any], records: list[tuple[dict[str, Any], set[str], int]],
) -> list[tuple[dict[str, Any], set[str], int]]:
    old_link = resolve_event_link(event.get("registration_link"), "")
    old_token = unquote(urlsplit(old_link).path.rstrip("/").rsplit("/", 1)[-1]) if old_link else ""
    name = event_name_key(event.get("event_name"))
    date = _to_db_date(event.get("event_date"))
    event_time = _to_db_time(event.get("event_time"))
    matches: list[tuple[tuple[bool, ...], tuple[dict[str, Any], set[str], int]]] = []
    for record, identifiers, priority in records:
        link = resolve_event_link(record.get("registration_link"), "")
        if name and event_name_key(record.get("event_name")) != name:
            continue
        candidate_date = _to_db_date(record.get("event_date"))
        if date and candidate_date and candidate_date != date:
            continue
        new_token = unquote(urlsplit(link).path.rstrip("/").rsplit("/", 1)[-1]) if link else ""
        same_link = bool(old_link and link and event_url_key(old_link) == event_url_key(link))
        same_identifier = bool(old_token and (
            old_token in identifiers or (
                old_token == new_token and len(old_token) >= 6 and old_token not in ("events", "register", "tickets", "details")
            )
        ))
        if not name and not (same_link or same_identifier):
            continue
        candidate_time = _to_db_time(record.get("event_time"))
        if not same_identifier and event_time not in (None, time()) and candidate_time not in (None, time()):
            if candidate_time != event_time:
                continue
        location = event_name_key(event.get("location"))
        candidate_location = event_name_key(record.get("location"))
        if not (same_identifier or same_link) and location and candidate_location and location != candidate_location:
            continue
        rank = (same_link or same_identifier, bool(date and date == candidate_date),
                bool(event_time and event_time == candidate_time), bool(location and location == candidate_location))
        matches.append((rank, (record, identifiers, priority)))
    if not matches:
        return []
    strongest = max(rank for rank, _ in matches)
    selected = [item for rank, item in matches if rank == strongest]
    for index, (record, identifiers, _) in enumerate(selected):
        for other, other_ids, _ in selected[index + 1:]:
            dates = [_to_db_date(item.get("event_date")) for item in (record, other)]
            times = [_to_db_time(item.get("event_time")) for item in (record, other)]
            if (all(dates) and dates[0] != dates[1]) or (all(times) and times[0] != times[1]):
                return []
            if not (identifiers & other_ids or same_event_identity(record, other)):
                return []
    return sorted(selected, key=lambda item: item[2], reverse=True)


def _recovered_event_title_matches(expected: str | None, published: str | None) -> bool:
    """Allow an event landing page to omit the series label from its listing title."""
    actual = event_name_key(published)
    if not actual:
        return False
    if actual == event_name_key(expected):
        return True
    _, separator, title = (expected or "").partition(":")
    return bool(separator and len(actual.split()) >= 2 and actual == event_name_key(title))


async def enrich_events_by_ids(
    event_ids: list[int] | None = None,
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Run enrichment and retry failed or skipped events once after the first pass."""
    pending = await asyncio.to_thread(get_events_pending_enrichment, event_ids)
    registration_links = {int(row["id"]): row.get("registration_link") for row in pending}
    outcomes: dict[int, dict[str, Any]] = {}
    rate_limit_deadlines: dict[str, float] = {}
    stats = {"enriched_count": 0, "updated_count": 0, "failed_count": 0, "skipped_count": 0, "skipped_no_link_count": 0}

    async def report(payload: dict[str, Any], *, retry: bool = False) -> None:
        event_id = payload["event_id"]
        previous = outcomes.get(event_id)
        outcome = {key: payload[key] for key in ("status", "name", "url", "error", "missing_link")}
        outcome["saved"] = payload["saved"] or bool(previous and previous["saved"])
        outcomes[event_id] = outcome
        for result, delta in ((previous, -1), (outcome, 1)):
            if result is None:
                continue
            stats[f"{result['status']}_count"] += delta
            if result["status"] == "enriched" and result["saved"]:
                stats["updated_count"] += delta
            if result["missing_link"]:
                stats["skipped_no_link_count"] += delta
        if on_progress is not None:
            progress = {**payload, **stats}
            if retry:
                progress["retry"] = True
            await on_progress(progress)

    if pending:
        if on_progress is not None:
            await on_progress({"completed": 0, "total": len(pending), **stats})
        await _enrich_events_once(pending, report, rate_limit_deadlines)
    retry_ids = [
        event_id
        for event_id, outcome in outcomes.items() if outcome["status"] in ("failed", "skipped")
    ]
    if retry_ids:
        # Reload by ID so the retry can use a repaired link or try source recovery.
        retry_rows = await asyncio.to_thread(get_events_pending_enrichment, retry_ids)
        retry_rows = [
            row for row in retry_rows
            if row.get("registration_link") or outcomes[int(row["id"])]["status"] == "failed"
        ]
        if retry_rows:
            if on_progress is not None:
                await on_progress({"retry": True, "completed": 0, "total": len(retry_rows), **stats})

            async def report_retry(payload: dict[str, Any]) -> None:
                await report(payload, retry=True)

            await _enrich_events_once(retry_rows, report_retry, rate_limit_deadlines, final_attempt=True)
            unresolved_ids = [int(row["id"]) for row in retry_rows if outcomes[int(row["id"])]["status"] != "enriched"]
            if unresolved_ids:
                try:
                    await asyncio.to_thread(clear_unusable_event_information, unresolved_ids)
                except Exception as exc:
                    logger.warning("Could not clear unusable event information after enrichment retries: %s", exc)

    return {
        "total": len(pending),
        **stats,
        "failures": [
            {"id": event_id, "name": outcome["name"],
             "url": outcome["url"] or registration_links[event_id] or "", "error": outcome["error"]}
            for event_id, outcome in outcomes.items() if outcome["status"] == "failed"
        ],
    }


async def _enrich_events_once(
    pending: list[dict[str, Any]], on_progress: Callable[[dict[str, Any]], Awaitable[None]],
    rate_limit_deadlines: dict[str, float],
    *,
    final_attempt: bool = False,
) -> None:
    """Enrich a single batch using the current registration links and source websites."""

    name_by_id = {int(row["id"]): (row.get("event_name") or "") for row in pending}
    rows_by_id = {int(row["id"]): row for row in pending}
    items = [(int(row["id"]), (row.get("registration_link") or "").strip()) for row in pending]

    db_lock = asyncio.Lock()
    source_tasks: dict[str, asyncio.Task[list[tuple[dict[str, Any], set[str], int]]]] = {}
    recovered_links: dict[int, str] = {}
    source_fields: dict[int, dict[str, Any]] = {}
    invalid_links: set[int] = set()

    async def fill_from_registration_page(
        event: dict[str, Any], details: PageDetails, fetch_detail: Callable[..., Awaitable[PageDetails]],
    ) -> PageDetails:
        if not isinstance(details, EventPageDetails) or details.fetch_status != "ok" or not details.registration_destination:
            return details
        missing = [
            field for field in _DETAIL_BACKFILL_FIELDS
            if event.get(field) is None and not details.event_fields.get(field)
        ]
        name = event.get("event_name") or details.event_fields.get("event_name")
        if not missing or not name:
            return details

        registration = await fetch_detail(
            details.registration_destination,
            expected_name=name,
            expected_date=event.get("event_date") or details.event_fields.get("event_date"),
        )
        if isinstance(registration, EventPageDetails) and (
            registration.fetch_status == "ok" or (
                registration.verified_event and registration.fetch_status == "Could not fetch: no meaningful event details"
            )
        ):
            for field in missing:
                if registration.event_fields.get(field):
                    details.event_fields[field] = registration.event_fields[field]
        return details

    async def recover_missing(
        event_id: int, details: PageDetails, fetch_detail: Callable[..., Awaitable[PageDetails]],
    ) -> PageDetails:
        event = rows_by_id[event_id]
        source = (event.get("source_website") or "").strip()
        status = details.fetch_status
        if (
            event.get("registration_link")
            and _is_incomplete_event_information(event.get("event_information"))
            and (
                status in ("Could not fetch: HTTP 404", "Could not fetch: HTTP 410", "Could not fetch: page not found")
                or (status.startswith("Could not fetch: invalid registration link") and "resolve hostname" not in status.lower())
            )
        ):
            invalid_links.add(event_id)
        details = await fill_from_registration_page(event, details, fetch_detail)
        fields = details.event_fields if isinstance(details, EventPageDetails) and status == "ok" else {}
        if status == "ok" and all(event.get(field) is not None or fields.get(field) for field in ("event_date", "event_name")):
            return details
        if status == "Could not fetch: HTTP 429":
            return details
        if not source:
            return details
        try:
            if source not in source_tasks:
                source_tasks[source] = asyncio.create_task(asyncio.to_thread(_source_event_links, source))
            matches = _match_source_event(event, await source_tasks[source])
            if matches:
                source_fields[event_id] = {}
                for field in (*_ENRICHABLE_FIELDS, "event_information"):
                    values = {record[field] for record, _, _ in matches if record.get(field) is not None}
                    if len(values) == 1:
                        source_fields[event_id][field] = values.pop()
            if status == "ok":
                return details
            links = {record["registration_link"]: False for record, _, _ in matches
                     if record.get("registration_link") and record["registration_link"] != event.get("registration_link")}
            matched = source_fields.get(event_id, {})
            name = event.get("event_name") or matched.get("event_name")
            event_date = _to_db_date(event.get("event_date"))
            for record, _, _ in matches:
                candidate = record.get("detail_candidate")
                if candidate and event_date and _to_db_date(record.get("event_date")) == event_date:
                    if candidate != event.get("registration_link"):
                        links.setdefault(candidate, True)
            for link, inferred in list(links.items())[:3]:
                replacement = await fetch_detail(link, expected_name=name, expected_date=event_date or matched.get("event_date"))
                # Confirm inferred routes with the matched event metadata before claiming the link.
                if inferred and not (
                    isinstance(replacement, EventPageDetails) and replacement.verified_event
                    and _recovered_event_title_matches(name, replacement.event_fields.get("event_name"))
                    and _to_db_date(replacement.event_fields.get("event_date")) == event_date
                ):
                    continue
                if replacement.fetch_status == "ok" or (
                    isinstance(replacement, EventPageDetails) and replacement.verified_event
                    and replacement.fetch_status == "Could not fetch: no meaningful event details"
                ):
                    recovered_links[event_id] = link
                    return await fill_from_registration_page(event, replacement, fetch_detail)
        except Exception as exc:
            if status != "ok":
                return details.model_copy(update={"fetch_status": f"{status}; source recovery failed: {exc}"})
        return details

    async def handle_item_done(
        completed: int,
        total_items: int,
        event_id: int,
        details: PageDetails,
    ) -> None:
        status = "skipped"
        err_msg: str | None = None
        info_text: str | None = None

        fields = dict(source_fields.get(event_id, {}))
        if isinstance(details, EventPageDetails) and (
            details.fetch_status == "ok" or (details.verified_event and details.fetch_status.startswith("Could not fetch: no meaningful event details"))
        ):
            fields.update(details.event_fields)
        if details.fetch_status == "ok" and details.sections:
            info_text = format_event_information(details)
        else:
            info_text = fields.pop("event_information", None)
        recovered_link = recovered_links.get(event_id)
        clear_invalid = final_attempt and event_id in invalid_links and not recovered_link
        saved = False
        if info_text or fields or recovered_link or clear_invalid:
            try:
                async with db_lock:
                    old_link = rows_by_id[event_id].get("registration_link")
                    saved = await asyncio.to_thread(
                        update_event_information, event_id, info_text, old_link=old_link,
                        recovered_link=recovered_link, fields=fields, clear_invalid_link=clear_invalid,
                    )
                    if not saved and recovered_link:
                        err_msg = "Recovered link belongs to another record or the original record changed."
                        saved = await asyncio.to_thread(update_event_information, event_id, info_text, fields=fields)
            except Exception:
                err_msg = f"Could not save enrichment for event id={event_id}."

        prior_information = rows_by_id[event_id].get("event_information")
        missing_link = details.fetch_status == "Could not fetch: missing registration link" and not err_msg
        has_valid_info = not _is_incomplete_event_information(info_text) or not _is_incomplete_event_information(prior_information)
        verified_field_save = bool(
            saved and (
                details.fetch_status == "ok"
                or recovered_link
                or (isinstance(details, EventPageDetails) and details.verified_event)
            )
        )
        if not err_msg and (verified_field_save or (details.fetch_status == "ok" and has_valid_info)):
            status = "enriched"
        elif missing_link:
            status = "skipped"
        elif err_msg or details.fetch_status != "ok":
            status = "failed"
            err_msg = err_msg or details.fetch_status

        await on_progress({
            "completed": completed,
            "total": total_items,
            "event_id": event_id,
            "name": name_by_id.get(event_id, ""),
            "url": details.url,
            "status": status,
            "error": err_msg,
            "missing_link": missing_link,
            "saved": saved,
            "event_information": info_text if status == "enriched" else None,
        })

    await fetch_many_page_details(
        items, on_item_done=handle_item_done, recover_missing=recover_missing, event_names=name_by_id,
        event_dates={event_id: row.get("event_date") for event_id, row in rows_by_id.items()},
        rate_limit_deadlines=rate_limit_deadlines,
    )

