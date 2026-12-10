"""Record-Exporter enrichment service: scrapes detail URLs and updates `events.event_information` by ID."""

from __future__ import annotations

import asyncio
from datetime import time
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit

from app.data_extractor.event_identity import event_name_key, event_url_key, resolve_event_link
from app.data_extractor.fetcher import next_listing_page
from app.data_extractor.instruction_parser import build_unified_event_plan
from app.data_extractor.service import _extract_listing_pages, _parse_fetch_metadata, map_row_to_db_record
from app.db.repository import (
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
    """Read the original source and a bounded chain of observed pagination links."""
    plan = build_unified_event_plan("Events")
    records = []
    visited: set[str] = set()
    url: str | None = source_url
    while url and url not in visited and len(visited) < 10:
        visited.add(url)
        pages, _ = _extract_listing_pages([url], plan, None, force_render=(url == source_url))
        next_url = None
        for html, rows, _, _ in reversed(pages[url]):
            for row in rows:
                record = map_row_to_db_record(row, plan)
                record["source_website"] = source_url
                identifiers = {value.split(":", 1)[1] for value in row.data.get("__event_identifiers__", [])}
                description = row.data.get("__event_description__")
                if description and has_meaningful_details([("Source listing", description)], expected_name=record["event_name"] or ""):
                    record["event_information"] = f"## Source listing\n{description}"
                if record["event_name"] or record["registration_link"]:
                    records.append((record, identifiers, row.data.get("__link_priority__", 1)))
                alternate = row.data.get("__observed_event_link__")
                if alternate and alternate != record["registration_link"]:
                    records.append(({**record, "registration_link": alternate}, identifiers, 1))
            base_url = _parse_fetch_metadata(html).get("final_url") or url
            next_url = next_url or next_listing_page(html, base_url)
        url = next_url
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


async def enrich_events_by_ids(
    event_ids: list[int] | None = None,
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Run enrichment and retry failed or skipped events once after the first pass."""
    pending = await asyncio.to_thread(get_events_pending_enrichment, event_ids)
    registration_links = {int(row["id"]): row.get("registration_link") for row in pending}
    outcomes: dict[int, dict[str, Any]] = {}
    rate_limit_deadlines: dict[str, float] = {}
    stats = {"enriched_count": 0, "failed_count": 0, "skipped_count": 0}

    async def report(payload: dict[str, Any], *, retry: bool = False) -> None:
        event_id = payload["event_id"]
        previous = outcomes.get(event_id)
        if previous:
            stats[f"{previous['status']}_count"] -= 1
        stats[f"{payload['status']}_count"] += 1
        outcomes[event_id] = {key: payload[key] for key in ("status", "name", "url", "error")}
        if on_progress is not None:
            progress = {**payload, **stats}
            if retry:
                progress["retry"] = True
            await on_progress(progress)

    if pending:
        await _enrich_events_once(pending, report, rate_limit_deadlines)
    retry_targets = {
        event_id: registration_links[event_id]
        for event_id, outcome in outcomes.items() if outcome["status"] in ("failed", "skipped")
    }
    if retry_targets:
        # The first pass may have repaired or cleared a registration link.
        retry_rows = await asyncio.to_thread(get_events_pending_enrichment, list(retry_targets))
        if retry_rows:
            if on_progress is not None:
                await on_progress({"retry": True, "completed": 0, "total": len(retry_rows), **stats})

            async def report_retry(payload: dict[str, Any]) -> None:
                await report(payload, retry=True)

            await _enrich_events_once(retry_rows, report_retry, rate_limit_deadlines)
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

    async def recover_missing(
        event_id: int, details: PageDetails, fetch_detail: Callable[..., Awaitable[PageDetails]],
    ) -> PageDetails:
        event = rows_by_id[event_id]
        source = (event.get("source_website") or "").strip()
        status = details.fetch_status
        if event.get("registration_link") and (
            status in ("Could not fetch: HTTP 404", "Could not fetch: HTTP 410", "Could not fetch: page not found")
            or (status.startswith("Could not fetch: invalid registration link") and "resolve hostname" not in status.lower())
            or getattr(details, "wrong_occurrence", False)
        ):
            invalid_links.add(event_id)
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
            links = list(dict.fromkeys(record["registration_link"] for record, _, _ in matches
                                       if record.get("registration_link") and record["registration_link"] != event.get("registration_link")))
            for link in links[:3]:
                matched = source_fields.get(event_id, {})
                replacement = await fetch_detail(
                    link, expected_name=event.get("event_name") or matched.get("event_name"),
                    expected_date=event.get("event_date") or matched.get("event_date"),
                )
                if replacement.fetch_status == "ok" or (
                    isinstance(replacement, EventPageDetails) and replacement.verified_event
                    and replacement.fetch_status == "Could not fetch: no meaningful event details"
                ):
                    recovered_links[event_id] = link
                    return replacement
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
        clear_invalid = event_id in invalid_links and not recovered_link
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
                        await asyncio.to_thread(update_event_information, event_id, info_text, fields=fields)
            except Exception:
                err_msg = f"Could not save enrichment for event id={event_id}."

        if saved and info_text:
            status = "enriched"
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
            "event_information": info_text if saved else None,
        })

    await fetch_many_page_details(
        items, on_item_done=handle_item_done, recover_missing=recover_missing, event_names=name_by_id,
        event_dates={event_id: row.get("event_date") for event_id, row in rows_by_id.items()},
        rate_limit_deadlines=rate_limit_deadlines,
    )

