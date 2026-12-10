"""Multi-format export route (Excel, CSV, JSON, PDF) backed directly by PostgreSQL `events`."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from app.config import MAX_RECORDS_PER_EXPORT
from app.db.repository import get_events_by_ids, list_events
from app.record_exporter.exporters import get_exporter
from app.record_exporter.exporters.base import event_row_to_display_dict
from app.record_exporter.page_scraper import parse_event_information
from app.record_exporter.zip_builder import build_zip
from app.schemas import ExportRequest

router = APIRouter()


@router.post("/export/{fmt}")
async def export_events(fmt: str, req: ExportRequest) -> Response:
    try:
        exporter = get_exporter(fmt)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if req.event_ids:
        if len(req.event_ids) > MAX_RECORDS_PER_EXPORT:
            raise HTTPException(
                status_code=400,
                detail=f"Maximum {MAX_RECORDS_PER_EXPORT} events allowed per export.",
            )
        events = await asyncio.to_thread(get_events_by_ids, req.event_ids)
    else:
        events = await asyncio.to_thread(list_events, MAX_RECORDS_PER_EXPORT, None)

    if not events:
        raise HTTPException(status_code=404, detail="No events available in database to export.")

    if req.mode == "individual":
        rendered: list[tuple[str, bytes]] = []
        for ev in events:
            rec_id = int(ev["id"])
            display = event_row_to_display_dict(ev)
            details = parse_event_information(
                ev.get("event_information"),
                url=str(ev.get("registration_link") or ""),
            )
            rendered.append((f"event_{rec_id}.{exporter.extension}", exporter.export(rec_id, display, details)))

        if len(rendered) == 1:
            filename, content = rendered[0]
            return Response(
                content=content,
                media_type=exporter.media_type,
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

        zip_bytes = build_zip(rendered)
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="events_{exporter.extension}.zip"'},
        )

    content = await asyncio.to_thread(exporter.export_summary, events)
    filename = f"unified_events.{exporter.extension}"
    return Response(
        content=content,
        media_type=exporter.media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
