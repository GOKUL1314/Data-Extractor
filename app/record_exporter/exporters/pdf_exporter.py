"""Unicode-safe PDF exporter using bundled DejaVu Sans fonts."""

from __future__ import annotations

from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.config import FONTS_DIR
from app.record_exporter.exporters.base import BaseExporter, event_row_to_display_dict
from app.record_exporter.page_scraper import parse_event_information
from app.schemas import PageDetails

_FONT_REGULAR = "DejaVuSans"
_FONT_BOLD = "DejaVuSans-Bold"
_FONTS_REGISTERED = False


def _ensure_fonts() -> tuple[str, str]:
    global _FONTS_REGISTERED
    if _FONTS_REGISTERED:
        return _FONT_REGULAR, _FONT_BOLD

    regular_path = FONTS_DIR / "DejaVuSans.ttf"
    bold_path = FONTS_DIR / "DejaVuSans-Bold.ttf"
    if not regular_path.exists():
        raise FileNotFoundError(f"Bundled font not found: {regular_path}")

    pdfmetrics.registerFont(TTFont(_FONT_REGULAR, str(regular_path)))
    if bold_path.exists():
        pdfmetrics.registerFont(TTFont(_FONT_BOLD, str(bold_path)))
        pdfmetrics.registerFontFamily(
            _FONT_REGULAR, normal=_FONT_REGULAR, bold=_FONT_BOLD
        )
        bold_name = _FONT_BOLD
    else:
        bold_name = _FONT_REGULAR

    _FONTS_REGISTERED = True
    return _FONT_REGULAR, bold_name


def _html_text(text: str) -> str:
    escaped = escape(text or "")
    return escaped.replace("\r\n", "\n").replace("\n", "<br/>")


def _draw_page_number(canvas, doc) -> None:
    canvas.saveState()
    font_name, _ = _ensure_fonts()
    canvas.setFont(font_name, 9)
    canvas.setFillColor(colors.HexColor("#64748B"))
    canvas.drawRightString(A4[0] - 18 * mm, 12 * mm, f"Page {doc.page}")
    canvas.restoreState()


class PdfExporter(BaseExporter):
    extension = "pdf"
    media_type = "application/pdf"

    def _build_record_story(
        self,
        story: list,
        record_number: int,
        record: dict[str, str],
        page_details: PageDetails,
        styles: dict[str, ParagraphStyle],
    ) -> None:
        heading_label = record.get("Name") or f"Event {record_number}"
        story.append(Paragraph(_html_text(f"Event #{record_number}: {heading_label}"), styles["title"]))

        table_data = [
            [
                Paragraph("Field", styles["table_header"]),
                Paragraph("Value", styles["table_header"]),
            ]
        ]
        for field_name, field_val in record.items():
            table_data.append(
                [
                    Paragraph(_html_text(field_name), styles["cell_key"]),
                    Paragraph(_html_text(field_val or "-"), styles["cell_val"]),
                ]
            )

        avail_width = A4[0] - 36 * mm
        table = Table(table_data, colWidths=[avail_width * 0.30, avail_width * 0.70], repeatRows=1)
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E2E8F0")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.append(table)
        story.append(Spacer(1, 10))
        story.append(Paragraph("Details from the event page", styles["section_header"]))

        if page_details.url:
            story.append(Paragraph(f"<b>URL:</b> {_html_text(page_details.url)}", styles["body"]))
        if page_details.title:
            story.append(Paragraph(f"<b>Page Title:</b> {_html_text(page_details.title)}", styles["body"]))

        if page_details.fetch_status.startswith("Could not fetch:"):
            story.append(Paragraph(_html_text(page_details.fetch_status), styles["body"]))
        elif page_details.sections:
            for sec in page_details.sections:
                story.append(Paragraph(_html_text(sec.heading), styles["sub_heading"]))
                story.append(Paragraph(_html_text(sec.content), styles["body"]))
        elif page_details.fetch_status == "skipped":
            story.append(Paragraph("No page details available for this event.", styles["body"]))
        else:
            story.append(Paragraph("No additional sections extracted.", styles["body"]))

    def _create_styles(self, font_regular: str, font_bold: str) -> dict[str, ParagraphStyle]:
        base_styles = getSampleStyleSheet()
        return {
            "title": ParagraphStyle(
                "RecordTitle",
                parent=base_styles["Title"],
                fontName=font_bold,
                fontSize=15,
                leading=20,
                textColor=colors.HexColor("#0F172A"),
                alignment=0,
                spaceAfter=10,
            ),
            "section_header": ParagraphStyle(
                "SectionBanner",
                parent=base_styles["Heading2"],
                fontName=font_bold,
                fontSize=12.5,
                leading=16,
                textColor=colors.HexColor("#1E293B"),
                spaceBefore=10,
                spaceAfter=6,
            ),
            "sub_heading": ParagraphStyle(
                "PageSubHeading",
                parent=base_styles["Heading3"],
                fontName=font_bold,
                fontSize=10.5,
                leading=14,
                textColor=colors.HexColor("#1D4ED8"),
                spaceBefore=6,
                spaceAfter=3,
            ),
            "body": ParagraphStyle(
                "BodyTextUnicode",
                parent=base_styles["BodyText"],
                fontName=font_regular,
                fontSize=9.5,
                leading=13.5,
                textColor=colors.HexColor("#1E293B"),
                splitLongWords=1,
                spaceAfter=5,
            ),
            "cell_key": ParagraphStyle(
                "CellKey",
                fontName=font_bold,
                fontSize=9,
                leading=12.5,
                textColor=colors.HexColor("#0F172A"),
                splitLongWords=1,
            ),
            "cell_val": ParagraphStyle(
                "CellVal",
                fontName=font_regular,
                fontSize=9,
                leading=12.5,
                textColor=colors.HexColor("#1E293B"),
                splitLongWords=1,
            ),
            "table_header": ParagraphStyle(
                "TableHeader",
                fontName=font_bold,
                fontSize=9.5,
                leading=13,
                textColor=colors.HexColor("#0F172A"),
            ),
        }

    def export(
        self,
        record_number: int,
        record: dict[str, str],
        page_details: PageDetails,
    ) -> bytes:
        font_regular, font_bold = _ensure_fonts()
        styles = self._create_styles(font_regular, font_bold)
        buf = BytesIO()
        doc = SimpleDocTemplate(
            buf,
            pagesize=A4,
            leftMargin=18 * mm,
            rightMargin=18 * mm,
            topMargin=18 * mm,
            bottomMargin=20 * mm,
            title=f"Event {record_number}",
        )
        story: list = []
        self._build_record_story(story, record_number, record, page_details, styles)
        doc.build(story, onFirstPage=_draw_page_number, onLaterPages=_draw_page_number)
        return buf.getvalue()

    def export_summary(self, events: list[dict]) -> bytes:
        font_regular, font_bold = _ensure_fonts()
        styles = self._create_styles(font_regular, font_bold)
        buf = BytesIO()
        doc = SimpleDocTemplate(
            buf,
            pagesize=A4,
            leftMargin=18 * mm,
            rightMargin=18 * mm,
            topMargin=18 * mm,
            bottomMargin=20 * mm,
            title="Unified Events Report",
        )
        story: list = []
        for idx, ev in enumerate(events):
            if idx > 0:
                story.append(PageBreak())
            rec_id = int(ev.get("id") or (idx + 1))
            display = event_row_to_display_dict(ev)
            details = parse_event_information(
                ev.get("event_information"),
                url=str(ev.get("registration_link") or ""),
            )
            self._build_record_story(story, rec_id, display, details, styles)

        if not story:
            story.append(Paragraph("No events available.", styles["body"]))

        doc.build(story, onFirstPage=_draw_page_number, onLaterPages=_draw_page_number)
        return buf.getvalue()
