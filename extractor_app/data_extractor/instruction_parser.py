# core/instruction_parser.py - Rule-based instruction parser converting user prompts into exact column schemas.
# Preserves every requested field in typed order using Title Case headers,
# matches longest phrases first, supports compound "<entity> name/link/url" columns,
# triggers section-only mode only when appropriate, and detects optional topic filters.

import re
from typing import List, Optional, Set, Tuple
from app.data_extractor.synonyms import (
    COLUMN_DATA_TYPES,
    ENTITY_SINGULAR_MAP,
    TOPIC_KEYWORDS,
    match_synonym,
    normalize_compound_phrase,
)
from app.data_extractor.schemas import ColumnSpec, ExtractionPlan
from app.utils.logger import logger

# Filler words and command prefixes to strip from individual field phrases
FILLER_WORDS: Set[str] = {
    "collect",
    "all",
    "with",
    "upcoming",
    "the",
    "extract",
    "get",
    "find",
    "please",
    "top",
    "of",
    "for",
    "a",
    "an",
    "items",
    "records",
    "data",
    "list",
    "from",
    "each",
    "every",
    "containing",
    "fields",
    "columns",
    "info",
    "information",
}

_GENERIC_SECTION_STOPWORDS: Set[str] = {
    "a",
    "an",
    "the",
    "this",
    "that",
    "each",
    "every",
    "from",
    "in",
    "on",
    "section",
    "heading",
    "date",
    "timeline",
}

_EVENT_ROLE_INDICATORS: Set[str] = {
    "Date",
    "Time",
    "Location",
    "Host",
    "Host Name",
    "Host Link",
    "Registration_status",
}

_ITEM_NOUN_RE = re.compile(
    r"\b([a-z0-9_-]+)\s+(?:events?|jobs?|meetups?|articles?|stories|courses?|products?|listings?|calendars?|hackathons?|conferences?)\b",
    re.IGNORECASE,
)


def _clean_phrase(phrase: str) -> str:
    """Removes filler words and punctuation from an extracted field phrase."""
    cleaned = re.sub(r"[^\w\s-]", " ", phrase)
    tokens = cleaned.strip().split()
    meaningful = [tok for tok in tokens if tok.lower() not in FILLER_WORDS]
    return " ".join(meaningful).strip()


def _format_user_header(cleaned_phrase: str) -> str:
    """
    Formats a cleaned field phrase in Title Case, normalizing known plural entity prefixes
    in compound '<entity> name/link/url' columns (e.g. 'Calendars name' -> 'Calendar Name').
    """
    compound = normalize_compound_phrase(cleaned_phrase)
    if compound:
        return compound[0]

    words = cleaned_phrase.split()
    formatted: List[str] = []
    for idx, word in enumerate(words):
        lower = word.lower()
        if idx == 0 and len(words) > 1 and lower in ENTITY_SINGULAR_MAP and words[1].lower() in ("name", "link", "url"):
            word = ENTITY_SINGULAR_MAP[lower]
        if lower == "url" and len(words) > 1:
            formatted.append("URL")
        else:
            formatted.append(word.capitalize())
    return " ".join(formatted)


def _detect_topic(instruction: str) -> Optional[str]:
    """
    Detects a topic keyword word immediately preceding an item noun
    (e.g., 'tech events', 'AI jobs', 'Python jobs').
    Returns the topic key only if present in TOPIC_KEYWORDS; otherwise None.
    """
    if not instruction:
        return None
    for match in _ITEM_NOUN_RE.finditer(instruction):
        candidate = match.group(1).strip().lower()
        if candidate in TOPIC_KEYWORDS:
            return candidate
    return None


def _detect_target_section(instruction: str, columns: List[ColumnSpec]) -> Optional[str]:
    """
    Triggers section-only mode (target_section) ONLY when:
      1. The instruction explicitly contains the word 'section' (e.g. 'popular calendars section',
         '<noun> section'), OR
      2. The instruction mentions 'calendar'/'calendars' and requests NONE of the event fields
         (Date, Time, Location, Host / Host Name / Host Link, Registration Link / Link).
    """
    if not instruction:
        return None

    has_section_word = bool(re.search(r"\bsection\b", instruction, re.IGNORECASE))
    if has_section_word:
        if re.search(r"\bcalendars?\b", instruction, re.IGNORECASE):
            return "calendars"
        match = re.search(r"\b([a-z]{3,})\s+section\b", instruction, re.IGNORECASE)
        if match:
            candidate = match.group(1).strip().lower()
            if candidate not in _GENERIC_SECTION_STOPWORDS:
                return candidate

    mentions_calendars_plural = bool(re.search(r"\bcalendars\b", instruction, re.IGNORECASE))
    mentions_calendar_fields = any(
        col.canonical_role in ("Calendar Name", "Calendar Link")
        or col.name in ("Calendar Name", "Calendar Link")
        for col in columns
    )
    mentions_events = bool(re.search(r"\bevents?\b", instruction, re.IGNORECASE))
    if (mentions_calendars_plural or mentions_calendar_fields) and not mentions_events:
        has_event_field = any(
            (col.canonical_role in _EVENT_ROLE_INDICATORS)
            or (col.name in _EVENT_ROLE_INDICATORS)
            or ("registration" in col.name.lower() and "link" in col.name.lower())
            for col in columns
        )
        if not has_event_field:
            return "calendars"

    return None


def _resolve_field_spec(raw_chunk: str) -> Optional[Tuple[str, str, str]]:
    """
    Resolves one raw user phrase into (header_name, canonical_role, data_type).
    Preserves user's words in Title Case as header_name and selects canonical_role longest-first.
    """
    cleaned_phrase = _clean_phrase(raw_chunk)
    if not cleaned_phrase:
        return None

    compound = normalize_compound_phrase(cleaned_phrase)
    if compound:
        header_name, canonical_role = compound
    else:
        header_name = _format_user_header(cleaned_phrase)
        canonical_role = match_synonym(cleaned_phrase) or match_synonym(raw_chunk.strip()) or header_name
        if canonical_role == "Registration_status":
            header_name = "Registration_status"

    # Determine data type from canonical role or trailing word
    data_type = COLUMN_DATA_TYPES.get(canonical_role)
    if not data_type:
        lower_header = header_name.lower()
        if lower_header.endswith((" link", " url")) or lower_header in ("link", "url"):
            data_type = "url"
        elif "date" in lower_header:
            data_type = "date"
        elif "time" in lower_header:
            data_type = "time"
        else:
            data_type = "string"

    return header_name, canonical_role, data_type


def parse_instruction(instruction: str) -> ExtractionPlan:
    """
    Parses a natural language instruction into an ExtractionPlan with one column per requested field.
    Preserves the user's Title Case phrasing and typed order, keeping 'Source Website' last.
    """
    if not instruction or not instruction.strip():
        instruction = "Collect items with Name and Link"

    raw_text = instruction.strip()

    # If the user used "with", the field list is after the final "with".
    # Without "with", treat plain-English prompt sentences (e.g. "Popular events in San Francisco")
    # as default Name + Link extraction rather than turning the whole sentence into a column header.
    has_with = " with " in f" {raw_text.lower()} "
    if has_with:
        parts = re.split(r"\bwith\b", raw_text, flags=re.IGNORECASE)
        candidate_field_part = parts[-1]
    else:
        candidate_field_part = raw_text

    # Split by commas, semicolons, newlines, "and", or "&"
    split_chunks = re.split(r"[,;\n]|\band\b|&", candidate_field_part, flags=re.IGNORECASE)

    planned_columns: List[ColumnSpec] = []
    seen_headers: Set[str] = set()

    non_empty_chunks = [c.strip() for c in split_chunks if c.strip()]
    is_plain_prompt_without_fields = False
    if not has_with and len(non_empty_chunks) == 1:
        cleaned_single = _clean_phrase(non_empty_chunks[0])
        is_exact_field = bool(
            normalize_compound_phrase(cleaned_single)
            or (cleaned_single.lower() in {syn for syns in (
                "name", "title", "date", "time", "location", "host", "link", "url",
                "event name", "event date", "event time", "event link", "registration link",
                "host name", "host link", "calendar name", "calendar link", "registration status",
            ) for syn in (syns,)})
        )
        if not is_exact_field and (
            _ITEM_NOUN_RE.search(raw_text)
            or re.search(r"\b(?:events?|calendars?|hackathons?|conferences?|meetups?|listings?)\b", raw_text, re.IGNORECASE)
        ):
            is_plain_prompt_without_fields = True

    if not is_plain_prompt_without_fields:
        for trimmed in non_empty_chunks:
            resolved = _resolve_field_spec(trimmed)
            if not resolved:
                continue

            base_header, canonical_role, data_type = resolved

            # Never merge or drop a requested field: disambiguate duplicate headers if needed
            unique_header = base_header
            if unique_header in seen_headers:
                suffix_num = 2
                while f"{base_header} ({suffix_num})" in seen_headers:
                    suffix_num += 1
                unique_header = f"{base_header} ({suffix_num})"

            seen_headers.add(unique_header)
            planned_columns.append(
                ColumnSpec(
                    name=unique_header,
                    data_type=data_type,
                    description=f"Requested field ({canonical_role})",
                    canonical_role=canonical_role,
                )
            )

    # Fallback if parsing yielded no columns
    if not planned_columns:
        planned_columns = [
            ColumnSpec(name="Name", data_type="string", description="Item title or headline", canonical_role="Name"),
            ColumnSpec(name="Link", data_type="url", description="Source or registration link", canonical_role="Link"),
        ]
        seen_headers = {"Name", "Link"}

    # Always keep "Source Website" last
    planned_columns = [c for c in planned_columns if c.name != "Source Website"]
    planned_columns.append(
        ColumnSpec(
            name="Source Website",
            data_type="url",
            description="Original website URL",
            canonical_role="Source Website",
        )
    )

    col_names = [c.name for c in planned_columns]

    # Choose group_by by deterministic priority (matching canonical role or header)
    def _find_group_col(target_role: str) -> Optional[str]:
        for c in planned_columns:
            if c.name == target_role or c.canonical_role == target_role:
                return c.name
        return None

    group_by = (
        _find_group_col("Date")
        or _find_group_col("Category")
        or _find_group_col("Host")
        or _find_group_col("Host Name")
        or _find_group_col("Location")
    )
    if not group_by:
        for c in planned_columns:
            if c.canonical_role not in ("Link", "Host Link", "Calendar Link", "Source Website") and c.name != "Source Website":
                group_by = c.name
                break
        if not group_by:
            group_by = col_names[0]

    target_section = _detect_target_section(raw_text, planned_columns)
    topic = _detect_topic(raw_text)
    logger.info(
        f"Rule-based parser generated {len(planned_columns)} columns: {col_names}. "
        f"Group by: '{group_by}'. Target section: '{target_section}'. Topic: '{topic}'."
    )
    return ExtractionPlan(
        instruction=instruction,
        columns=planned_columns,
        group_by=group_by,
        target_section=target_section,
        topic=topic,
    )


UNIFIED_EVENT_COLUMNS: List[ColumnSpec] = [
    ColumnSpec(name="Date", data_type="date", description="Event date", canonical_role="Date"),
    ColumnSpec(name="Time", data_type="time", description="Event time", canonical_role="Time"),
    ColumnSpec(name="Name", data_type="string", description="Event name", canonical_role="Name"),
    ColumnSpec(name="Host", data_type="string", description="Event host", canonical_role="Host"),
    ColumnSpec(name="Host Link", data_type="url", description="Host website", canonical_role="Host Link"),
    ColumnSpec(
        name="Registration_status",
        data_type="string",
        description="Registration availability",
        canonical_role="Registration_status",
    ),
    ColumnSpec(name="Location", data_type="string", description="Event location", canonical_role="Location"),
    ColumnSpec(
        name="Registration Link",
        data_type="url",
        description="Individual event detail URL",
        canonical_role="Link",
    ),
    ColumnSpec(
        name="Source Website",
        data_type="url",
        description="Original listing website",
        canonical_role="Source Website",
    ),
]


def build_unified_event_plan(instruction: str) -> ExtractionPlan:
    """
    Parses the plain-English instruction (detecting topic filters, section targets,
    and any custom columns) and ensures all canonical columns required by the unified
    PostgreSQL `events` table are included so fields like Date, Time, Host, Host Link,
    Registration Status, Location, and Registration Link are always extracted when available.
    """
    parsed = parse_instruction(instruction)
    existing_roles = {c.canonical_role for c in parsed.columns if c.canonical_role}
    existing_names = {c.name.lower() for c in parsed.columns}

    merged_columns: List[ColumnSpec] = [
        c for c in parsed.columns if c.name != "Source Website"
    ]
    for canonical_col in UNIFIED_EVENT_COLUMNS:
        if canonical_col.name == "Source Website":
            continue
        if (
            canonical_col.canonical_role not in existing_roles
            and canonical_col.name.lower() not in existing_names
        ):
            merged_columns.append(canonical_col)
            if canonical_col.canonical_role:
                existing_roles.add(canonical_col.canonical_role)
            existing_names.add(canonical_col.name.lower())

    merged_columns.append(
        ColumnSpec(
            name="Source Website",
            data_type="url",
            description="Original listing website",
            canonical_role="Source Website",
        )
    )

    group_by = parsed.group_by
    for c in merged_columns:
        if c.canonical_role == "Date" or c.name == "Date":
            group_by = c.name
            break

    return ExtractionPlan(
        instruction=parsed.instruction,
        columns=merged_columns,
        group_by=group_by,
        target_section=parsed.target_section,
        topic=parsed.topic,
    )
