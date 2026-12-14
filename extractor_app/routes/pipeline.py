"""Unified automated pipeline route: Data-Extractor -> PostgreSQL -> Record-Exporter."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.data_extractor.service import (
    extract_and_store_events,
    extract_events_from_stored_calendars,
    finalize_calendar_summary_after_enrichment,
)
from app.db.migrations import apply_migrations
from app.db.repository import get_events_by_ids, list_events
from app.record_exporter.service import enrich_events_by_ids
from app.schemas import PipelineRunRequest

router = APIRouter()


@router.post("/pipeline/run")
async def run_unified_pipeline(req: PipelineRunRequest, request: Request) -> StreamingResponse:
    """
    Executes the full automated workflow on a single submission and streams
    NDJSON progress updates separately for Extraction/DB Insert and Detail Enrichment:
      1. Data-Extractor parses instructions, fetches listing URLs, extracts & normalizes events.
      2. Batch-inserts basic event fields into PostgreSQL (`event_information` = NULL).
      3. Record-Exporter enriches events having valid `registration_link` values and
         updates `event_information` in-place on the original PostgreSQL row by `id`.
    """
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def on_extract_progress(message: str, pct: float, payload: dict[str, Any] | None) -> None:
        loop.call_soon_threadsafe(
            queue.put_nowait,
            {
                "type": "extraction_progress",
                "message": message,
                "progress": round(pct, 3),
                "detail": payload,
            },
        )

    async def on_enrich_progress(payload: dict[str, Any]) -> None:
        await queue.put({"type": "enrichment_progress", **payload})

    async def runner() -> None:
        try:
            if getattr(request.app.state, "migration_error", None):
                await asyncio.to_thread(apply_migrations)
                request.app.state.migration_error = None
            # Phase A: Data-Extractor -> PostgreSQL batch insert
            extract_summary = await asyncio.to_thread(
                extract_and_store_events,
                req.urls,
                req.description,
                None,
                req.apply_topic_filter,
                on_extract_progress,
            )

            matched_ids: list[int] = extract_summary["matched_ids"]
            enrichment_targets: list[dict[str, Any]] = extract_summary["enrichment_targets"]
            initial_rows = (
                await asyncio.to_thread(get_events_by_ids, matched_ids)
                if matched_ids
                else []
            )

            site_statuses = [
                {
                    "url": r.site_info.url,
                    "site_type": r.site_info.site_type,
                    "reason": r.site_info.reason,
                    "status": r.status,
                    "strategy": r.strategy_used,
                    "rows_found": len(r.rows),
                    "error": r.error_message,
                }
                for r in extract_summary["site_results"]
            ]

            await queue.put(
                {
                    "type": "extraction_complete",
                    "extracted_count": extract_summary["extracted_count"],
                    "inserted_count": extract_summary["inserted_count"],
                    "updated_count": extract_summary.get("updated_count", 0),
                    "db_duplicate_count": extract_summary["db_duplicate_count"],
                    "awaiting_enrichment_count": len(enrichment_targets),
                    "skipped_no_link_count": extract_summary["skipped_no_link_count"],
                    "skipped_no_date_count": extract_summary.get("skipped_no_date_count", 0),
                    "topic_filter_applied": extract_summary["topic_filter_applied"],
                    "topic_filter_name": extract_summary["topic_filter_name"],
                    "topic_filter_removed": extract_summary["topic_filter_removed"],
                    "calendars_found_count": extract_summary.get("calendars_found_count", 0),
                    "calendars_inserted_count": extract_summary.get("calendars_inserted_count", 0),
                    "calendars_duplicate_count": extract_summary.get("calendars_duplicate_count", 0),
                    "calendar_urls_checked": extract_summary.get("calendar_urls_checked", 0),
                    "calendar_events_extracted": extract_summary.get("calendar_events_extracted", 0),
                    "calendar_events_inserted": extract_summary.get("calendar_events_inserted", 0),
                    "calendar_events_updated": extract_summary.get("calendar_events_updated", 0),
                    "calendar_events_duplicates": extract_summary.get("calendar_events_duplicates", 0),
                    "calendar_events_failed": extract_summary.get("calendar_events_failed", 0),
                    "site_results": site_statuses,
                    "source_summary": extract_summary["source_summary"],
                    "events": initial_rows,
                }
            )

            # Phase B: Record-Exporter -> scrape detail pages & UPDATE event_information
            target_ids = [int(t["id"]) for t in enrichment_targets]
            if target_ids:
                enrich_summary = await enrich_events_by_ids(
                    event_ids=target_ids,
                    on_progress=on_enrich_progress,
                )
            else:
                enrich_summary = {
                    "total": 0,
                    "enriched_count": 0,
                    "failed_count": 0,
                    "skipped_count": 0,
                    "failures": [],
                }

            final_cal_results, cal_summary_report = await asyncio.to_thread(
                finalize_calendar_summary_after_enrichment,
                extract_summary.get("calendar_results") or [],
                enrich_summary,
            )
            final_rows = (
                await asyncio.to_thread(get_events_by_ids, matched_ids)
                if matched_ids
                else []
            )
            await queue.put(
                {
                    "type": "done",
                    "enrichment_summary": enrich_summary,
                    "calendar_results": final_cal_results,
                    "calendar_summary_report": cal_summary_report,
                    "events": final_rows,
                }
            )
        except Exception as exc:
            await queue.put({"type": "error", "message": str(exc)})
        finally:
            await queue.put(None)

    task = asyncio.create_task(runner())

    async def event_stream():
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield json.dumps(item, ensure_ascii=False) + "\n"
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")


@router.post("/pipeline/enrich-pending")
async def enrich_pending_events() -> StreamingResponse:
    """Stream enrichment for pending PostgreSQL events, including events with missing detail fields."""
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def on_enrich_progress(payload: dict[str, Any]) -> None:
        await queue.put({"type": "enrichment_progress", **payload})

    async def runner() -> None:
        try:
            summary = await enrich_events_by_ids(event_ids=None, on_progress=on_enrich_progress)
            rows = await asyncio.to_thread(list_events, 500, None)
            await queue.put({"type": "done", "enrichment_summary": summary, "events": rows})
        except Exception as exc:
            await queue.put({"type": "error", "message": str(exc)})
        finally:
            await queue.put(None)

    task = asyncio.create_task(runner())

    async def event_stream():
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield json.dumps(item, ensure_ascii=False) + "\n"
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")


@router.post("/pipeline/extract-calendars")
async def extract_from_stored_calendars_endpoint(include_past_tabs: bool = False) -> dict[str, Any]:
    """Scrapes all URLs stored in `calenders`, upserts events into `events`, and enriches them."""
    cal_summary = await asyncio.to_thread(
        extract_events_from_stored_calendars,
        "Popular events",
        None,
        None,
        None,
        include_past_tabs,
    )
    target_ids = [int(t["id"]) for t in cal_summary.get("enrichment_targets", [])]
    enrich_summary = (
        await enrich_events_by_ids(event_ids=target_ids)
        if target_ids
        else {"total": 0, "enriched_count": 0, "failed_count": 0, "skipped_count": 0, "failures": []}
    )
    final_cal_results, report = await asyncio.to_thread(
        finalize_calendar_summary_after_enrichment,
        cal_summary.get("calendar_results") or [],
        enrich_summary,
    )
    total_updated = sum(int(item.get("updated_count", 0) or 0) for item in final_cal_results)
    total_dups = sum(int(item.get("duplicate_count", 0) or 0) for item in final_cal_results)
    return {
        **{
            k: v
            for k, v in cal_summary.items()
            if k not in ("enrichment_targets", "calendar_results", "summary_report")
        },
        "updated_count": total_updated,
        "duplicate_count": total_dups,
        "calendar_results": final_cal_results,
        "summary_report": report,
        "enrichment_summary": enrich_summary,
    }
