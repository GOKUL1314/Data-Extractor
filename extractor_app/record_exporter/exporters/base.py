"""Base exporter interface and spreadsheet formula-injection sanitization."""

from __future__ import annotations

from abc import ABC, abstractmethod

from app.schemas import PageDetails

_FORMULA_PREFIXES = ("=", "+", "-", "@")


def sanitize_spreadsheet_value(value: str | None) -> str:
    """Prefixes values starting with =, +, -, or @ with a single quote to prevent formula injection."""
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def event_row_to_display_dict(row: dict) -> dict[str, str]:
    """Maps a PostgreSQL `events` row dict into clean human-readable display fields (excluding event_information)."""
    return {
        "ID": str(row.get("id", "")),
        "Date": str(row.get("event_date") or ""),
        "Time": str(row.get("event_time") or ""),
        "Name": str(row.get("event_name") or ""),
        "Host": str(row.get("host_name") or ""),
        "Host Link": str(row.get("host_link") or ""),
        "Registration Status": str(row.get("registration_status") or ""),
        "Location": str(row.get("location") or ""),
        "Region": str(row.get("region") or ""),
        "Registration Link": str(row.get("registration_link") or ""),
        "Source Website": str(row.get("source_website") or ""),
    }


class BaseExporter(ABC):
    extension: str
    media_type: str

    @abstractmethod
    def export(
        self,
        record_number: int,
        record: dict[str, str],
        page_details: PageDetails,
    ) -> bytes:
        """Renders a single record and its page details to file bytes."""

    @abstractmethod
    def export_summary(self, events: list[dict]) -> bytes:
        """Renders a list of PostgreSQL event dicts into one summary file."""
