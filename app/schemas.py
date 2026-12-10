"""Unified Pydantic schemas for API requests, responses, and page details."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


class PageSection(BaseModel):
    heading: str
    content: str


class PageDetails(BaseModel):
    url: str = ""
    title: str = ""
    fetch_status: str = "skipped"
    sections: list[PageSection] = Field(default_factory=list)


class PipelineRunRequest(BaseModel):
    urls: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    apply_topic_filter: bool = True


class EventRecord(BaseModel):
    id: int
    event_date: str | None = None
    event_time: str | None = None
    event_name: str | None = None
    host_name: str | None = None
    host_link: str | None = None
    registration_status: str | None = None
    location: str | None = None
    region: str | None = None
    registration_link: str | None = None
    source_website: str | None = None
    event_information: str | None = None


class EventsListResponse(BaseModel):
    total: int
    events: list[EventRecord]


class CalenderRecord(BaseModel):
    id: int
    calender_name: str
    calender_link: str


class CalendersListResponse(BaseModel):
    total: int
    calenders: list[CalenderRecord]


class ExportRequest(BaseModel):
    event_ids: list[int] | None = None
    mode: Literal["summary", "individual"] = "summary"


ExportFormat = Literal["xlsx", "csv", "json", "pdf"]
