"""Shared checks for event page content and details already saved as text."""

from __future__ import annotations

import re
from typing import Iterable

from app.data_extractor.event_identity import event_name_key


# Uses whitespace expressions supported by both Python and PostgreSQL.
_SOFT_RATE_LIMIT_PATTERN = (
    r"too\s+many\s+requests|you\s+(?:have\s+)?exceeded\s+(?:the\s+)?rate\s+limit|"
    r"rate\s+limit\s+(?:exceeded|reached)|your\s+requests?\s+(?:are|is)\s+being\s+rate.limit"
)
SOFT_ERROR_PATTERN = (
    rf"{_SOFT_RATE_LIMIT_PATTERN}|something\s+went\s+wrong[.!]?\s+(?:while\s+talking\s+to\s+the\s+server|please\s+try\s+again)|"
    r"preview\s+is\s+(?:not\s+available|unavailable)|(?:internal\s+server\s+error|bad\s+gateway|gateway\s+timeout)\s*[:.!]|"
    r"application\s+error\s*[:.!]|an\s+unexpected\s+error\s+(?:has\s+)?occurred|"
    r"the\s+server\s+(?:is\s+temporarily\s+unavailable|encountered\s+an\s+error)|"
    r"enable\s+javascript\s+(?:and\s+cookies\s+)?to\s+(?:continue|run\s+this\s+app)|"
    r"verify\s+(?:that\s+)?you\s+are\s+(?:a\s+)?human"
)
_SOFT_ERROR = re.compile(SOFT_ERROR_PATTERN, re.I)
_SOFT_RATE_LIMIT = re.compile(_SOFT_RATE_LIMIT_PATTERN, re.I)
_ERROR_SUMMARY = re.compile(r"^(?:something went wrong|please try again later|an error occurred|service unavailable|"
                            r"(?:internal )?server error|bad gateway|gateway timeout|preview unavailable|too many requests|"
                            r"page not found|event not found|access denied|forbidden)[.!]?$", re.I)
_METADATA_HEADINGS = {
    "location", "venue", "address", "date", "time", "date and time", "host", "organizer", "hosted by", "organizers",
}
_LISTING_SUMMARY = re.compile(
    r"^[\w .&/()+,#-]{0,90}(?:conference|masterclass|workshop|meetup|event|webinar|summit)\s+"
    r"(?:online|virtual|in [\w .&,()'\-\u2013\u2014]{1,105})[.!]?$", re.I,
)
_ERROR_CODE = re.compile(r"^(?:http\s+|error\s+)?(403|404|410|429|5\d\d)(?:\s*$|[.!]$|\s*[:|/\-\u2013\u2014]|"
                         r"\s+(?:not found|gone|forbidden|access denied|too many requests|error|internal server error|"
                         r"server error|service unavailable|gateway timeout|bad gateway)\b)", re.I)


def detail_error(text: str) -> str | None:
    summary = " ".join(text.split())
    code = _ERROR_CODE.match(text.strip())
    if _SOFT_RATE_LIMIT.search(text) or (code and code[1] == "429"):
        return "Could not fetch: HTTP 429"
    if code or _SOFT_ERROR.search(text) or _ERROR_SUMMARY.fullmatch(summary):
        if (code and code[1] in ("404", "410")) or summary.lower().rstrip(".!") in ("page not found", "event not found"):
            return "Could not fetch: page not found"
        return "Could not fetch: error page"
    return None


def has_meaningful_details(sections: Iterable[tuple[str, str]], title: str = "", expected_name: str = "") -> bool:
    repeated = {event_name_key(title), event_name_key(expected_name)}
    for heading, content in sections:
        text = " ".join(content.split())
        if (len(text) >= 15 and event_name_key(text) not in repeated
            and event_name_key(heading) not in _METADATA_HEADINGS
            and not detail_error(heading) and not detail_error(content)
            and not _LISTING_SUMMARY.fullmatch(text)):
            return True
    return False


def is_error_only_information(text: str) -> bool:
    """Identify stored error pages while preserving descriptions with usable sections."""
    title = re.search(r"^Page Title:[ \t]*(.*)$", text, re.M)
    blocks = re.split(r"^##[ \t]+([^\r\n]+)\r?\n", text, flags=re.M)
    sections = list(zip(blocks[1::2], blocks[2::2]))
    if not sections:
        body = text[title.end():] if title and title.start() == 0 else text
        sections = [("", paragraph) for paragraph in re.split(r"\r?\n\s*\r?\n", body)]
    page_title = title.group(1) if title else ""
    has_error = detail_error(page_title) or any(detail_error(heading) or detail_error(body) for heading, body in sections)
    if not has_error or has_meaningful_details(sections, page_title):
        return False
    # Preserve a description if a separate error paragraph was saved under the same heading.
    paragraphs = ((heading, paragraph) for heading, body in sections if detail_error(body)
                  for paragraph in re.split(r"\r?\n\s*\r?\n", body) if len(paragraph.split()) >= 12)
    return not has_meaningful_details(paragraphs, page_title)
