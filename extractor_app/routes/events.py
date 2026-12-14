"""Routes for querying stored events and PostgreSQL health status."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Query, Request

from app.db.connection import check_connection
from app.db.migrations import apply_migrations
from app.db.repository import count_events, list_calenders, list_events
from app.schemas import CalenderRecord, CalendersListResponse, EventRecord, EventsListResponse

router = APIRouter()


@router.get("/health")
async def health_check(request: Request) -> dict:
    try:
        if getattr(request.app.state, "migration_error", None):
            await asyncio.to_thread(apply_migrations)
            request.app.state.migration_error = None
        db_info = await asyncio.to_thread(check_connection)
        total = await asyncio.to_thread(count_events)
        return {
            "status": "ok",
            "database": db_info["database"],
            "total_events": total,
        }
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}") from exc


@router.get("/events", response_model=EventsListResponse)
async def get_stored_events(
    limit: int = Query(default=500, ge=1, le=2000),
    source_website: str | None = Query(default=None),
) -> EventsListResponse:
    rows = await asyncio.to_thread(list_events, limit, source_website)
    total = await asyncio.to_thread(count_events)
    return EventsListResponse(
        total=total,
        events=[EventRecord(**r) for r in rows],
    )


@router.get("/calenders", response_model=CalendersListResponse)
async def get_stored_calenders(
    limit: int = Query(default=500, ge=1, le=2000),
) -> CalendersListResponse:
    rows = await asyncio.to_thread(list_calenders, limit)
    return CalendersListResponse(
        total=len(rows),
        calenders=[CalenderRecord(**r) for r in rows],
    )
