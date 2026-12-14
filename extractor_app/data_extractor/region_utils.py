"""Region resolution helpers for mapping event listing URLs, page titles, and locations to clean region names."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

# Canonical region names keyed by lowercase slug, abbreviation, or alias.
_REGION_ALIASES: dict[str, str] = {
    "sf": "San Francisco",
    "sfo": "San Francisco",
    "san-francisco": "San Francisco",
    "san francisco": "San Francisco",
    "sanfrancisco": "San Francisco",
    "bay-area": "Bay Area",
    "bay area": "Bay Area",
    "silicon-valley": "Silicon Valley",
    "silicon valley": "Silicon Valley",
    "ny": "New York",
    "nyc": "New York",
    "new-york": "New York",
    "new york": "New York",
    "new-york-city": "New York",
    "new york city": "New York",
    "la": "Los Angeles",
    "los-angeles": "Los Angeles",
    "los angeles": "Los Angeles",
    "sd": "San Diego",
    "san-diego": "San Diego",
    "san diego": "San Diego",
    "san-jose": "San Jose",
    "san jose": "San Jose",
    "dc": "Washington, D.C.",
    "washington-dc": "Washington, D.C.",
    "washington dc": "Washington, D.C.",
    "washington-d-c": "Washington, D.C.",
    "seattle": "Seattle",
    "austin": "Austin",
    "boston": "Boston",
    "chicago": "Chicago",
    "miami": "Miami",
    "denver": "Denver",
    "atlanta": "Atlanta",
    "portland": "Portland",
    "dallas": "Dallas",
    "houston": "Houston",
    "phoenix": "Phoenix",
    "philadelphia": "Philadelphia",
    "london": "London",
    "paris": "Paris",
    "berlin": "Berlin",
    "amsterdam": "Amsterdam",
    "lisbon": "Lisbon",
    "madrid": "Madrid",
    "barcelona": "Barcelona",
    "munich": "Munich",
    "zurich": "Zurich",
    "stockholm": "Stockholm",
    "dublin": "Dublin",
    "dubai": "Dubai",
    "abu-dhabi": "Abu Dhabi",
    "abu dhabi": "Abu Dhabi",
    "singapore": "Singapore",
    "tokyo": "Tokyo",
    "seoul": "Seoul",
    "hong-kong": "Hong Kong",
    "hong kong": "Hong Kong",
    "taipei": "Taipei",
    "bangkok": "Bangkok",
    "jakarta": "Jakarta",
    "manila": "Manila",
    "sydney": "Sydney",
    "melbourne": "Melbourne",
    "toronto": "Toronto",
    "vancouver": "Vancouver",
    "montreal": "Montreal",
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "blr": "Bengaluru",
    "mumbai": "Mumbai",
    "bom": "Mumbai",
    "delhi": "New Delhi",
    "new-delhi": "New Delhi",
    "new delhi": "New Delhi",
    "hyderabad": "Hyderabad",
    "hyd": "Hyderabad",
    "chennai": "Chennai",
    "pune": "Pune",
    "kolkata": "Kolkata",
    "ahmedabad": "Ahmedabad",
    "gurgaon": "Gurugram",
    "gurugram": "Gurugram",
    "noida": "Noida",
    "north-america": "North America",
    "north america": "North America",
    "south-america": "South America",
    "south america": "South America",
    "latin-america": "Latin America",
    "latin america": "Latin America",
    "latam": "Latin America",
    "europe": "Europe",
    "asia": "Asia",
    "africa": "Africa",
    "australia": "Australia",
    "india": "India",
    "uk": "United Kingdom",
    "usa": "United States",
}

_NON_REGION_WORDS = {
    "all",
    "events",
    "event",
    "discover",
    "explore",
    "calendar",
    "calendars",
    "tech",
    "ai",
    "upcoming",
    "popular",
    "featured",
    "community",
    "startup",
    "startups",
    "free",
    "local",
    "town",
    "city",
    "live",
    "weekly",
    "monthly",
    "annual",
    "best",
    "top",
    "new",
    "more",
    "other",
    "special",
    "private",
    "public",
    "world",
    "person",
    "luma",
    "eventbrite",
    "meetup",
    "english",
    "detail",
    "details",
    "table",
    "csv",
    "json",
    "excel",
    "postgresql",
    "database",
    "list",
    "home",
    "find",
    "d",
    "e",
    "cities",
    "online",
    "virtual",
    "remote",
    "worldwide",
    "global",
    "tba",
    "tbd",
    "not found",
    "none",
    "null",
}

_TITLE_REGION_PATTERNS = (
    re.compile(r"\bevents?\s+in\s+([^·|/\-—\n]+)", re.IGNORECASE),
    re.compile(r"^([A-Za-z][A-Za-z\s.\-']+?)\s+events?\b", re.IGNORECASE),
)

_INSTRUCTION_REGION_RE = re.compile(
    r"\b(?:in|near|around)\s+([A-Za-z][A-Za-z\s.,\-']+?)(?=\s+(?:with|and|from|for|on|at|events?|listings?|items?)\b|[.,;\n]|$)",
    re.IGNORECASE,
)


def _has_only_non_region_words(text: str) -> bool:
    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9]+", text)]
    return not tokens or all(tok in _NON_REGION_WORDS for tok in tokens)


def normalize_region_name(raw_region: Optional[str]) -> Optional[str]:
    """Normalizes a candidate region string via alias mapping and clean Title Case."""
    if not raw_region:
        return None
    cleaned = unquote(str(raw_region)).strip(" \t\r\n\"'.,;:/|-")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return None

    lower = cleaned.lower()
    if lower in _NON_REGION_WORDS:
        return None
    if lower in _REGION_ALIASES:
        return _REGION_ALIASES[lower]

    hyphenated = lower.replace(" ", "-")
    if hyphenated in _REGION_ALIASES:
        return _REGION_ALIASES[hyphenated]

    # Convert slug form like "san-francisco" or "new_york" -> "San Francisco"
    if "-" in cleaned or "_" in cleaned or "+" in cleaned:
        spaced = re.sub(r"[-_+]+", " ", cleaned).strip()
        if spaced.lower() in _REGION_ALIASES:
            return _REGION_ALIASES[spaced.lower()]
        if spaced.lower() in _NON_REGION_WORDS or _has_only_non_region_words(spaced):
            return None
        return " ".join(w.capitalize() for w in spaced.split())

    if _has_only_non_region_words(cleaned):
        return None

    return " ".join(w if w.isupper() and len(w) <= 3 else w.capitalize() for w in cleaned.split())


def infer_region_from_url(url: Optional[str]) -> Optional[str]:
    """Infers the region from listing URLs such as `luma.com/sf`, `lu.ma/nyc`, Eventbrite `/d/...`, or Meetup."""
    if not url:
        return None
    try:
        parsed = urlparse(str(url).strip())
    except Exception:
        return None

    # 1. Check query parameters first (e.g. ?location=San+Francisco, ?city=..., ?region=...)
    qs = parse_qs(parsed.query)
    for param in ("region", "city", "location", "place"):
        for val in qs.get(param, []):
            candidate = val
            if "--" in candidate:
                candidate = candidate.split("--")[-1]
            norm = normalize_region_name(candidate)
            if norm:
                return norm

    segments = [unquote(seg).strip() for seg in parsed.path.split("/") if seg.strip()]
    if not segments:
        return None

    # 2. Eventbrite pattern: /d/<state-or-country>--<city>/...
    for seg in segments:
        if "--" in seg:
            city_part = seg.split("--")[-1]
            norm = normalize_region_name(city_part)
            if norm:
                return norm

    # 3. Direct known alias match across path segments (e.g. lu.ma/sf, luma.com/sf, meetup.com/cities/us/ca/san_francisco)
    for seg in reversed(segments):
        seg_key = seg.lower().replace("_", "-")
        if seg_key in _REGION_ALIASES:
            return _REGION_ALIASES[seg_key]

    # 4. Meetup /cities/<country>/<state>/<city> pattern
    if "cities" in [s.lower() for s in segments] and len(segments) >= 2:
        norm = normalize_region_name(segments[-1])
        if norm:
            return norm

    return None


def infer_region_from_html(html: Optional[str]) -> Optional[str]:
    """Extracts a region name from listing page `<title>`, `og:title`, or `<h1>` headings."""
    if not html or "<" not in html:
        return None
    try:
        soup = BeautifulSoup(html[:120000], "html.parser")
    except Exception:
        return None

    candidates: list[str] = []
    if soup.title and soup.title.string:
        candidates.append(soup.title.string.strip())
    og_title = soup.find("meta", attrs={"property": "og:title"})
    if og_title and og_title.get("content"):
        candidates.append(str(og_title["content"]).strip())
    h1 = soup.find("h1")
    if h1:
        candidates.append(h1.get_text(" ", strip=True))

    for text in candidates:
        for pattern in _TITLE_REGION_PATTERNS:
            m = pattern.search(text)
            if not m:
                continue
            words = m.group(1).strip().split()
            while words and words[0].lower() in _NON_REGION_WORDS:
                words.pop(0)
            while words and words[-1].lower() in _NON_REGION_WORDS:
                words.pop()
            if not words or len(words) > 4:
                continue
            raw_place = " ".join(words)
            norm = normalize_region_name(raw_place)
            if norm:
                return norm
    return None


def infer_region_from_instruction(instruction: Optional[str]) -> Optional[str]:
    """Extracts a target region from a plain-English prompt like 'Popular events in San Francisco'."""
    if not instruction:
        return None
    for m in _INSTRUCTION_REGION_RE.finditer(instruction):
        raw_place = m.group(1).strip()
        norm = normalize_region_name(raw_place)
        if norm:
            return norm
    return None


def infer_region_from_location(location: Optional[str]) -> Optional[str]:
    """Extracts a clean city/region from an event's `location` string (ignoring street/online noise)."""
    if not location:
        return None
    text = str(location).strip()
    if not text or text.lower() in _NON_REGION_WORDS:
        return None
    parts = [part.strip() for part in text.split(",") if part.strip()]
    for part in parts:
        alias_key = part.lower()
        if alias_key in _REGION_ALIASES:
            return _REGION_ALIASES[alias_key]
    if len(parts) > 1:
        for part in parts:
            if re.search(r"\d", part) or re.fullmatch(r"[A-Z]{2}", part):
                continue
            norm = normalize_region_name(part)
            if norm:
                return norm
    return None


def resolve_event_region(
    source_url: Optional[str] = None,
    html: Optional[str] = None,
    instruction: Optional[str] = None,
    extracted_region: Optional[str] = None,
    location: Optional[str] = None,
) -> Optional[str]:
    """
    Determines the canonical region an event belongs to using strict priority:
      1. Explicit extracted region value (if provided and valid)
      2. Listing URL slug/path (e.g. `luma.com/sf` / `lu.ma/sf` -> 'San Francisco')
      3. Listing page HTML title/heading (e.g. 'Events in San Francisco')
      4. Plain-English instruction (e.g. 'Popular events in San Francisco')
      5. Event location fallback (e.g. 'San Francisco, CA')
    """
    return (
        normalize_region_name(extracted_region)
        or infer_region_from_url(source_url)
        or infer_region_from_html(html)
        or infer_region_from_instruction(instruction)
        or infer_region_from_location(location)
    )
