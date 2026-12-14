"""JSON exporter supporting both per-record and unified array summary output."""

from __future__ import annotations

import json

from app.record_exporter.exporters.base import BaseExporter
from app.schemas import PageDetails


class JsonExporter(BaseExporter):
    extension = "json"
    media_type = "application/json; charset=utf-8"

    def export(
        self,
        record_number: int,
        record: dict[str, str],
        page_details: PageDetails,
    ) -> bytes:
        payload = {
            "record_number": record_number,
            "record": record,
            "page_details": {
                "url": page_details.url,
                "title": page_details.title,
                "fetch_status": page_details.fetch_status,
                "sections": [
                    {"heading": sec.heading, "content": sec.content}
                    for sec in page_details.sections
                ],
            },
        }
        return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    def export_summary(self, events: list[dict]) -> bytes:
        return json.dumps(events, indent=2, ensure_ascii=False).encode("utf-8")
