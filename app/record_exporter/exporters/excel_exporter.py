"""Excel (.xlsx) exporter supporting per-record sheets and unified multi-tab summary workbooks."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from io import BytesIO
import re

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

from app.record_exporter.exporters.base import (
    BaseExporter,
    event_row_to_display_dict,
    sanitize_spreadsheet_value,
)
from app.schemas import PageDetails


def _sanitize_sheet_name(name: str) -> str:
    cleaned = re.sub(r"[:\\/?*\[\]]", "_", name or "").strip()
    return cleaned[:31] if cleaned else "Uncategorized"


def _date_sort_key(label: str) -> tuple[int, object]:
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return (0, datetime.strptime(label.strip(), fmt))
        except ValueError:
            continue
    return (1, label.lower())


class ExcelExporter(BaseExporter):
    extension = "xlsx"
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def export(
        self,
        record_number: int,
        record: dict[str, str],
        page_details: PageDetails,
    ) -> bytes:
        wb = openpyxl.Workbook()
        header_font = Font(bold=True)
        header_fill = PatternFill(start_color="EEF2F7", end_color="EEF2F7", fill_type="solid")
        wrap_top = Alignment(vertical="top", wrap_text=True)

        ws_rec = wb.active
        ws_rec.title = "Record Details"
        ws_rec.append(["Field", "Value"])
        for cell in ws_rec[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = wrap_top

        for field_name, field_val in record.items():
            row_idx = ws_rec.max_row + 1
            c1 = ws_rec.cell(row=row_idx, column=1, value=sanitize_spreadsheet_value(field_name))
            c2 = ws_rec.cell(row=row_idx, column=2, value=sanitize_spreadsheet_value(field_val))
            c1.data_type = "s"
            c2.data_type = "s"
            c1.alignment = wrap_top
            c2.alignment = wrap_top

        ws_rec.column_dimensions["A"].width = 28
        ws_rec.column_dimensions["B"].width = 80

        ws_page = wb.create_sheet("Page Details")
        ws_page.append(["Section", "Content"])
        for cell in ws_page[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = wrap_top

        page_rows: list[tuple[str, str]] = []
        if page_details.url:
            page_rows.append(("URL", page_details.url))
        if page_details.title:
            page_rows.append(("Page Title", page_details.title))
        if page_details.fetch_status.startswith("Could not fetch:"):
            page_rows.append(("Status", page_details.fetch_status))
        for sec in page_details.sections:
            page_rows.append((sec.heading, sec.content))

        if not page_rows:
            page_rows.append(("Status", "No page details available"))

        for section_name, section_content in page_rows:
            row_idx = ws_page.max_row + 1
            c1 = ws_page.cell(row=row_idx, column=1, value=sanitize_spreadsheet_value(section_name))
            c2 = ws_page.cell(row=row_idx, column=2, value=sanitize_spreadsheet_value(section_content))
            c1.data_type = "s"
            c2.data_type = "s"
            c1.alignment = wrap_top
            c2.alignment = wrap_top

        ws_page.column_dimensions["A"].width = 28
        ws_page.column_dimensions["B"].width = 90

        buf = BytesIO()
        wb.save(buf)
        wb.close()
        return buf.getvalue()

    def export_summary(self, events: list[dict]) -> bytes:
        wb = openpyxl.Workbook()
        header_font = Font(bold=True)
        header_fill = PatternFill(start_color="EEF2F7", end_color="EEF2F7", fill_type="solid")
        wrap_top = Alignment(vertical="top", wrap_text=True)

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
        col_widths = [8, 14, 10, 36, 24, 34, 20, 22, 20, 36, 32, 65]

        def write_sheet(ws, rows: list[dict]) -> None:
            ws.append(headers)
            for cell in ws[1]:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = wrap_top
            for ev in rows:
                d = event_row_to_display_dict(ev)
                vals = [
                    d["ID"],
                    d["Date"],
                    d["Time"],
                    d["Name"],
                    d["Host"],
                    d["Host Link"],
                    d["Registration Status"],
                    d["Location"],
                    d["Region"],
                    d["Registration Link"],
                    d["Source Website"],
                    ev.get("event_information") or "",
                ]
                row_idx = ws.max_row + 1
                for col_idx, val in enumerate(vals, start=1):
                    cell = ws.cell(
                        row=row_idx,
                        column=col_idx,
                        value=sanitize_spreadsheet_value(val),
                    )
                    cell.data_type = "s"
                    cell.alignment = wrap_top
            for idx, width in enumerate(col_widths, start=1):
                col_letter = openpyxl.utils.get_column_letter(idx)
                ws.column_dimensions[col_letter].width = width

        ws_all = wb.active
        ws_all.title = "All Data"
        write_sheet(ws_all, events)

        grouped: dict[str, list[dict]] = defaultdict(list)
        for ev in events:
            date_key = str(ev.get("event_date") or "").strip() or "Uncategorized"
            grouped[date_key].append(ev)

        used_names = {"All Data"}
        for cat in sorted(grouped.keys(), key=_date_sort_key):
            base = _sanitize_sheet_name(cat)
            name = base
            counter = 1
            while name in used_names:
                name = f"{base[:28]}_{counter}"
                counter += 1
            used_names.add(name)
            ws_cat = wb.create_sheet(name)
            write_sheet(ws_cat, grouped[cat])

        buf = BytesIO()
        wb.save(buf)
        wb.close()
        return buf.getvalue()
