"""CSV exporter supporting both per-record and unified table summary output."""

from __future__ import annotations

import csv
from io import StringIO

from app.record_exporter.exporters.base import (
    BaseExporter,
    event_row_to_display_dict,
    sanitize_spreadsheet_value,
)
from app.schemas import PageDetails


class CsvExporter(BaseExporter):
    extension = "csv"
    media_type = "text/csv; charset=utf-8"

    def export(
        self,
        record_number: int,
        record: dict[str, str],
        page_details: PageDetails,
    ) -> bytes:
        buf = StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(["Type", "Field", "Value"])

        for field_name, field_val in record.items():
            writer.writerow(
                [
                    "Record",
                    sanitize_spreadsheet_value(field_name),
                    sanitize_spreadsheet_value(field_val),
                ]
            )

        if page_details.url:
            writer.writerow(["Page section", "URL", sanitize_spreadsheet_value(page_details.url)])
        if page_details.title:
            writer.writerow(["Page section", "Page Title", sanitize_spreadsheet_value(page_details.title)])
        if page_details.fetch_status.startswith("Could not fetch:"):
            writer.writerow(["Page section", "Status", sanitize_spreadsheet_value(page_details.fetch_status)])

        for sec in page_details.sections:
            writer.writerow(
                [
                    "Page section",
                    sanitize_spreadsheet_value(sec.heading),
                    sanitize_spreadsheet_value(sec.content),
                ]
            )

        return buf.getvalue().encode("utf-8-sig")

    def export_summary(self, events: list[dict]) -> bytes:
        buf = StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        headers = [
            "ID",
            "Date",
            "Time",
            "Name",
            "Host",
            "Host Link",
            "Registration Status",
            "Location",
            "Region",
            "Registration Link",
            "Source Website",
            "Event Information",
        ]
        writer.writerow(headers)

        for ev in events:
            d = event_row_to_display_dict(ev)
            writer.writerow(
                [
                    sanitize_spreadsheet_value(d["ID"]),
                    sanitize_spreadsheet_value(d["Date"]),
                    sanitize_spreadsheet_value(d["Time"]),
                    sanitize_spreadsheet_value(d["Name"]),
                    sanitize_spreadsheet_value(d["Host"]),
                    sanitize_spreadsheet_value(d["Host Link"]),
                    sanitize_spreadsheet_value(d["Registration Status"]),
                    sanitize_spreadsheet_value(d["Location"]),
                    sanitize_spreadsheet_value(d["Region"]),
                    sanitize_spreadsheet_value(d["Registration Link"]),
                    sanitize_spreadsheet_value(d["Source Website"]),
                    sanitize_spreadsheet_value(ev.get("event_information") or ""),
                ]
            )

        return buf.getvalue().encode("utf-8-sig")
