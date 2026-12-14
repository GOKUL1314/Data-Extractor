"""Shared event-name and public-link normalization for matching listing records."""

import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit, urlunsplit

from app.data_extractor.date_utils import MONTH_MAP, WEEKDAY_MAP


_AUXILIARY_LABEL = re.compile(
    r"^(?:(?:add|save) (?:this event )?to (?:my |your )?calendar|download (?:calendar|ics|ical)|"
    r"share(?: this event| event| on .+)?|copy (?:the )?link|see all|view all|load more|next(?: page)?|previous(?: page)?|"
    r"list your event|hosting an event\?(?: .+)?|"
    r"sign in|log in|sign up|home|menu)[.!]?$", re.I,
)
_AUXILIARY_PATHS = {"ical", "icalendar", "add-to-calendar", "calendar-download", "download-ics", "share", "sharer.php", "sharearticle"}
_NAVIGATION_PATHS = {"login", "log-in", "sign-in", "signin", "signup", "sign-up", "account", "about", "privacy", "terms", "contact"}
_MONTHS = "|".join(sorted(MONTH_MAP, key=len, reverse=True))
_WEEKDAYS = "|".join(sorted(WEEKDAY_MAP, key=len, reverse=True))
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_DATE_LABEL = re.compile(
    rf"(?:(?:{_WEEKDAYS})[, ]+)?(?:(?:{_MONTHS})\.?\s+{_DAY}(?:\s*[-–—]\s*{_DAY})?(?:[, ]*\d{{2,4}})?|"
    rf"{_DAY}\s+(?:{_MONTHS})\.?(?:[, ]+\d{{2,4}})?|\d{{1,4}}[-/.]\d{{1,2}}(?:[-/.]\d{{2,4}})?)"
    r"(?:[t\s,]+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]m)?(?:\s*(?:z|[+-]\d{2}:?\d{2}|[a-z]{2,4}))?)?",
    re.I,
)


def event_name_key(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold()
    text = re.sub(r"['’]", "", text)
    return " ".join(re.findall(r"[^\W_]+", text))


def resolve_event_link(value: object, source_url: str) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or value.startswith(("#", "?")) or re.search(r"\s", value):
        return None
    try:
        url = urljoin(source_url, value)
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and not parts.username and not parts.password:
            return url
    except ValueError:
        pass
    return None


def is_event_name(value: str | None) -> bool:
    text = " ".join((value or "").split())
    return bool(text and not _DATE_LABEL.fullmatch(text) and not _AUXILIARY_LABEL.fullmatch(text)
                and text.lower() not in (*WEEKDAY_MAP, "today", "tomorrow", "yesterday", "not found"))


def resolve_event_detail_link(value: object, source_url: str, *labels: str) -> str | None:
    """Resolve a published detail link, excluding utility actions and navigation."""
    url = resolve_event_link(value, source_url)
    if not url or any(_AUXILIARY_LABEL.fullmatch(" ".join(label.split())) for label in labels):
        return None
    parts = urlsplit(url)
    try:
        hostname = (parts.hostname or "").rstrip(".").encode("idna")
    except UnicodeError:
        return None
    if len(hostname) > 253 or not re.fullmatch(rb"[a-zA-Z0-9_.:-]+", hostname):
        return None
    path = unquote(parts.path).strip("/").lower()
    segments = path.split("/")
    if (segments[0] in _NAVIGATION_PATHS or _AUXILIARY_PATHS.intersection(segments)
        or path in ("event/create", "events/create")
        or path.endswith((".ics", ".ical", ".icalendar")) or path.startswith("intent/tweet")
        or any(key.lower() in ("format", "output") and value.lower() in ("ics", "ical", "icalendar")
               or key.lower() == "action" and value.lower() == "template" and "calendar" in url.lower()
               for key, value in parse_qsl(parts.query))):
        return None
    return url


def event_url_key(url: str) -> str:
    parts = urlsplit(url)
    scheme = "https" if parts.scheme == "http" else parts.scheme
    return urlunsplit((scheme, parts.netloc.lower(), parts.path.rstrip("/"), parts.query, parts.fragment))
