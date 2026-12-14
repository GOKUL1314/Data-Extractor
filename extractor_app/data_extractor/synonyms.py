# core/synonyms.py - Centralized dictionary mapping user instruction terms to canonical roles & topics.
# Uses longest-phrase-first matching and supports compound "<entity> name" / "<entity> link|url" fields.

import re
from typing import Dict, List, Optional, Tuple

# Canonical semantic roles and their recognized keyword variants / synonyms.
# Longest phrases are always matched before shorter phrases.
SYNONYMS_MAP: Dict[str, List[str]] = {
    "Host Name": [
        "host name",
        "organizer name",
        "speaker name",
        "author name",
        "company name",
    ],
    "Host Link": [
        "host link",
        "host url",
        "organizer link",
        "organizer url",
        "speaker link",
        "speaker url",
        "author link",
        "author url",
        "company link",
        "company url",
    ],
    "Calendar Name": [
        "calendar name",
        "calendars name",
    ],
    "Calendar Link": [
        "calendar link",
        "calendar url",
        "calendars link",
        "calendars url",
    ],
    "Name": [
        "article title",
        "course name",
        "event name",
        "job title",
        "headline",
        "listing",
        "product",
        "position",
        "article",
        "title",
        "story",
        "topic",
        "event",
        "name",
        "role",
        "item",
        "job",
    ],
    "Date": [
        "application deadline",
        "last day to apply",
        "published date",
        "posting date",
        "date posted",
        "time posted",
        "event date",
        "deadline",
        "date",
        "when",
        "day",
    ],
    "Time": [
        "start time",
        "event time",
        "schedule",
        "timing",
        "hours",
        "time",
    ],
    "Host": [
        "hiring company",
        "organizer",
        "publisher",
        "employer",
        "company",
        "creator",
        "speaker",
        "author",
        "source",
        "host",
        "by",
    ],
    "Location": [
        "event location",
        "job location",
        "location",
        "address",
        "venue",
        "place",
        "where",
        "city",
    ],
    "Link": [
        "registration link",
        "details link",
        "article link",
        "source link",
        "apply link",
        "event link",
        "page link",
        "link",
        "href",
        "url",
    ],
    "Registration_status": [
        "registration_status",
        "registration_stutus",
        "registration status",
        "ticket status",
        "rsvp status",
        "availability",
    ],
    "Skills": [
        "required skills",
        "qualifications",
        "technologies",
        "requirements",
        "tech stack",
        "skills",
    ],
    "Description": [
        "description",
        "overview",
        "summary",
        "details",
        "snippet",
        "about",
        "bio",
    ],
    "Price": [
        "compensation",
        "ticket price",
        "salary",
        "price",
        "cost",
        "fee",
        "pay",
    ],
    "Points": [
        "upvotes",
        "points",
        "score",
        "votes",
        "karma",
    ],
    "Comments": [
        "number of comments",
        "comment count",
        "comments",
        "replies",
        "discuss",
    ],
    "Category": [
        "category",
        "genre",
        "type",
        "tags",
        "tag",
    ],
}

# Standard data types for canonical roles
COLUMN_DATA_TYPES: Dict[str, str] = {
    "Name": "string",
    "Date": "date",
    "Time": "time",
    "Host": "string",
    "Host Name": "string",
    "Host Link": "url",
    "Calendar Name": "string",
    "Calendar Link": "url",
    "Location": "string",
    "Link": "url",
    "Registration_status": "string",
    "Skills": "string",
    "Description": "string",
    "Price": "string",
    "Points": "number",
    "Comments": "number",
    "Category": "string",
    "Source Website": "url",
}

# Entity plural -> singular normalization for compound "<entity> name" / "<entity> link|url"
ENTITY_SINGULAR_MAP: Dict[str, str] = {
    "calendars": "calendar",
    "calendar": "calendar",
    "hosts": "host",
    "host": "host",
    "organizers": "organizer",
    "organizer": "organizer",
    "companies": "company",
    "company": "company",
    "speakers": "speaker",
    "speaker": "speaker",
    "authors": "author",
    "author": "author",
    "events": "event",
    "event": "event",
    "users": "user",
    "user": "user",
    "venues": "venue",
    "venue": "venue",
}

# Topic filter keyword lists keyed by lowercase topic word (matched before the item noun).
TOPIC_KEYWORDS: Dict[str, List[str]] = {
    "tech": [
        "ai", "ml", "data", "software", "developer", "engineer", "code", "hack",
        "startup", "founder", "robotics", "hardware", "cloud", "llm", "agent",
        "api", "python", "saas", "devops", "crypto", "security", "open source", "demo",
    ],
    "ai": [
        "ai", "ml", "llm", "agent", "agents", "gpt", "claude", "openai", "anthropic",
        "machine learning", "deep learning", "neural", "genai", "generative", "rag",
        "inference", "model", "models",
    ],
    "python": ["python", "django", "fastapi", "flask", "pytorch", "pandas", "jupyter"],
    "robotics": ["robotics", "robot", "robots", "hardware", "embodied", "automation", "drone"],
    "hardware": ["hardware", "robotics", "robot", "chip", "chips", "semiconductor", "pcb", "fpga", "iot"],
    "crypto": ["crypto", "web3", "blockchain", "defi", "solana", "ethereum", "bitcoin", "zk"],
    "startup": ["startup", "startups", "founder", "founders", "vc", "seed", "demo day", "pitch"],
    "data": ["data", "analytics", "sql", "database", "etl", "ml", "ai", "lakehouse", "spark"],
}

# Precomputed sorted list of (synonym, canonical) ordered longest phrase first
_SORTED_SYNONYMS: List[Tuple[str, str]] = sorted(
    [
        (syn, canonical)
        for canonical, syns in SYNONYMS_MAP.items()
        for syn in syns
    ],
    key=lambda pair: (len(pair[0].split()), len(pair[0])),
    reverse=True,
)


def normalize_compound_phrase(phrase: str) -> Optional[Tuple[str, str]]:
    """
    Matches compound '<entity> name' or '<entity> link/url' phrases.
    Returns (display_header, canonical_role) or None.
    """
    cleaned = re.sub(r"\s+", " ", (phrase or "").strip().lower())
    m = re.match(r"^([a-z]+)\s+(name|link|url)$", cleaned)
    if not m:
        return None
    raw_entity, attr = m.group(1), m.group(2)
    entity = ENTITY_SINGULAR_MAP.get(raw_entity)
    if not entity:
        return None

    display_header = f"{entity.capitalize()} {attr.upper() if attr == 'url' else attr.capitalize()}"
    # Check if there is an explicit canonical role for this compound phrase
    canonical = match_synonym(f"{entity} {attr}") or display_header
    return display_header, canonical


def match_synonym(phrase: str) -> Optional[str]:
    """
    Matches a normalized user phrase to a canonical role, strictly longest-phrase-first.
    
    Args:
        phrase: Normalized phrase string from user prompt.
        
    Returns:
        Optional[str]: Canonical role name if matched, else None.
    """
    cleaned = re.sub(r"\s+", " ", (phrase or "").strip().lower())
    if not cleaned:
        return None

    # 1. Exact match against canonical names or synonyms (longest first)
    for canonical in SYNONYMS_MAP:
        if cleaned == canonical.lower():
            return canonical
    for syn, canonical in _SORTED_SYNONYMS:
        if cleaned == syn:
            return canonical

    # 2. Whole-word boundary match ordered strictly longest phrase first
    for syn, canonical in _SORTED_SYNONYMS:
        if re.search(rf"\b{re.escape(syn)}\b", cleaned):
            return canonical

    return None
