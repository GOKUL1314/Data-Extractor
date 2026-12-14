"""SSRF-safe concurrent detail-page scraper with shared HTTPX client and shared Playwright fallback."""

from __future__ import annotations

import asyncio
import datetime
from email.utils import parsedate_to_datetime
import json
import math
import random
import re
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, NavigableString, Tag
import httpx
from pydantic import Field

from app.config import (
    BROWSER_FALLBACK_MAX_CONCURRENCY,
    PAGE_FETCH_DELAY_SECONDS,
    PAGE_FETCH_MAX_CONCURRENCY,
    PAGE_FETCH_RETRIES,
    PAGE_FETCH_TIMEOUT_SECONDS,
    USER_AGENT,
)
from app.data_extractor.event_identity import event_name_key, event_url_key, resolve_event_detail_link, resolve_event_link
from app.data_extractor.extractor import _extract_json_ld, _format_iso_datetime, _read_structured_event
from app.data_extractor.field_detectors import detect_registration_status
from app.db.repository import _to_db_date
from app.record_exporter.content_quality import detail_error, has_meaningful_details
from app.schemas import PageDetails, PageSection
from app.utils.url_safety import UnsafeURLError, validate_url

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_LABEL_CLASS_KEYWORDS = (
    "title-label",
    "card-title",
    "section-title",
    "section-heading",
    "accordion-title",
    "panel-title",
)
_STRIP_TAGS = {
    "script",
    "style",
    "noscript",
    "svg",
    "iframe",
    "template",
    "nav",
    "footer",
    "input",
    "select",
    "textarea",
}
_COOKIE_ATTR_RE = re.compile(r"cookie|consent|gdpr|onetrust|cybot", re.IGNORECASE)
_MISSING_PAGE_RE = re.compile(
    r"^(?:(?:http|error)\s+)?(?:(?:404|410)(?:\s*$|(?:\s*[:\-–—|/]\s*|\s+(?:page\s+)?(?:not found|gone|error)\b))|"
    r"page not found\b|event not found\b|not found(?:\s*$|[:\-–—|.!])|"
    r"this (?:event|page) (?:was not found|could not be found|does not exist))",
    re.IGNORECASE,
)
_ERROR_PAGE_RE = re.compile(
    r"^(?:(?:http|error)\s+)?(?:403(?:\s*$|(?:\s*[:\-–—|/]\s*|\s+(?:forbidden|access denied|error)\b))|"
    r"429(?:\s*$|(?:\s*[:\-–—|/]\s*|\s+(?:too many requests|rate limit(?:ed)?|error)\b))|"
    r"5\d\d(?:\s*$|(?:\s*[:\-–—|/]\s*|\s+(?:internal\s+)?(?:server\s+error|bad gateway|service unavailable|gateway timeout|error)\b))|"
    r"access denied\b|forbidden(?:\s*$|[:\-–—|.!])|service unavailable\b|internal server error\b)",
    re.IGNORECASE,
)
_NON_CONTENT_LD_TYPES = {
    "organization",
    "website",
    "breadcrumblist",
    "listitem",
    "searchaction",
    "person",
    "place",
    "postaladdress",
    "sitenavigationelement",
}
_GENERIC_TITLE_WORDS = {
    "a", "an", "and", "at", "by", "community", "conference", "demo", "edition",
    "event", "events", "for", "from", "hackathon", "in", "meetup", "night",
    "of", "on", "online", "session", "sf", "summit", "tech", "the", "to",
    "virtual", "webinar", "with", "workshop",
}
_REGISTRATION_HEADINGS = {"registration", "tickets", "registration status", "get tickets", "event registration"}
_REGISTRATION_ACTION = re.compile(
    r"^(?:register(?: now)?|rsvp(?: now)?|(?:get|buy|book) tickets?|official event page)"
    r"(?: (?:on|via|with) .+)?$", re.I,
)


class EventPageDetails(PageDetails):
    event_fields: dict[str, str] = Field(default_factory=dict, exclude=True)
    registration_destination: str | None = Field(default=None, exclude=True)
    verified_event: bool = Field(default=False, exclude=True)
    wrong_occurrence: bool = Field(default=False, exclude=True)


def _clean_text(text: str) -> str:
    text = _ZERO_WIDTH_RE.sub("", text or "")
    text = _WHITESPACE_RE.sub(" ", text)
    return text.strip()


def _is_cookie_banner(tag: Tag) -> bool:
    attrs = tag.attrs or {}
    tokens: list[str] = []
    for key in ("id", "class", "aria-label", "data-testid"):
        val = attrs.get(key)
        if isinstance(val, list):
            tokens.extend(str(v) for v in val)
        elif val:
            tokens.append(str(val))
    combined = " ".join(tokens)
    return bool(combined and _COOKIE_ATTR_RE.search(combined))


def _remove_noise(root: Tag) -> None:
    for tag in list(root.find_all(True)):
        if tag.parent is None:
            continue
        name = (tag.name or "").lower()
        if name in _STRIP_TAGS:
            tag.decompose()
            continue
        if tag.get("aria-hidden") == "true" or tag.has_attr("hidden"):
            tag.decompose()
            continue
        if name == "button" and not tag.has_attr("aria-expanded"):
            tag.decompose()
            continue
        if tag.get("role") == "navigation":
            tag.decompose()
            continue
        if _is_cookie_banner(tag):
            tag.decompose()
            continue


def _is_section_marker(tag: Tag) -> bool:
    name = (tag.name or "").lower()
    if name in _HEADING_TAGS or name in ("summary", "legend", "dt"):
        text = _clean_text(tag.get_text(" ", strip=True))
        return 0 < len(text) <= 140
    if tag.get("role") == "heading":
        text = _clean_text(tag.get_text(" ", strip=True))
        return 0 < len(text) <= 140

    classes = tag.get("class") or []
    class_str = " ".join(str(c).lower() for c in classes)
    if any(kw in class_str for kw in _LABEL_CLASS_KEYWORDS):
        if tag.find(_HEADING_TAGS) or tag.find(["p", "ul", "ol"]):
            return False
        text = _clean_text(tag.get_text(" ", strip=True))
        return 0 < len(text) <= 80

    return False


def _has_block_children(tag: Tag) -> bool:
    block_names = {
        "div", "section", "article", "main", "aside", "p", "ul", "ol", "li",
        "blockquote", "pre", "table", "dl", "dd", "dt",
        "h1", "h2", "h3", "h4", "h5", "h6", "header",
    }
    return any(
        isinstance(child, Tag) and (child.name or "").lower() in block_names
        for child in tag.children
    )


def _extract_tokens(root: Tag) -> list[tuple[str, str]]:
    """Walks the DOM tree in order and emits ('heading'|'bullet'|'para', text) tokens."""
    tokens: list[tuple[str, str]] = []

    def walk(node: Tag) -> None:
        if _is_section_marker(node):
            heading = _clean_text(node.get_text(" ", strip=True))
            if heading:
                tokens.append(("heading", heading))
            return

        name = (node.name or "").lower()
        if name == "li":
            nested_lists = node.find_all(["ul", "ol"], recursive=False)
            if nested_lists:
                direct_parts = []
                for child in node.children:
                    if isinstance(child, Tag) and (child.name or "").lower() in ("ul", "ol"):
                        continue
                    txt = (
                        _clean_text(child.get_text(" ", strip=True))
                        if isinstance(child, Tag)
                        else _clean_text(str(child))
                    )
                    if txt:
                        direct_parts.append(txt)
                if direct_parts:
                    tokens.append(("bullet", " ".join(direct_parts)))
                for nl in nested_lists:
                    walk(nl)
            else:
                text = _clean_text(node.get_text(" ", strip=True))
                if text:
                    tokens.append(("bullet", text))
            return

        if name in ("p", "blockquote", "pre", "dd"):
            if node.find(_is_section_marker):
                for child in node.children:
                    if isinstance(child, Tag):
                        walk(child)
                return
            text = _clean_text(node.get_text(" ", strip=True))
            if text:
                tokens.append(("para", text))
            return

        if not _has_block_children(node):
            text = _clean_text(node.get_text(" ", strip=True))
            if text:
                tokens.append(("para", text))
            return

        inline_buf: list[str] = []

        def flush_inline() -> None:
            if inline_buf:
                joined = _clean_text(" ".join(inline_buf))
                if joined:
                    tokens.append(("para", joined))
                inline_buf.clear()

        for child in node.children:
            if isinstance(child, NavigableString):
                txt = _clean_text(str(child))
                if txt:
                    inline_buf.append(txt)
            elif isinstance(child, Tag):
                cname = (child.name or "").lower()
                if cname in ("span", "a", "strong", "b", "em", "i", "code", "small", "time"):
                    if _is_section_marker(child):
                        flush_inline()
                        walk(child)
                    else:
                        txt = _clean_text(child.get_text(" ", strip=True))
                        if txt:
                            inline_buf.append(txt)
                else:
                    flush_inline()
                    walk(child)
        flush_inline()

    walk(root)
    return tokens


def _tokens_to_sections(tokens: list[tuple[str, str]], page_title: str) -> list[PageSection]:
    raw_sections: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    normalized_title = _clean_text(page_title).lower()

    def flush_section() -> None:
        nonlocal current_heading, current_lines
        if current_heading and current_lines:
            raw_sections.append((current_heading, current_lines))
        elif current_lines and not current_heading:
            raw_sections.append(("Overview", current_lines))
        current_lines = []

    for kind, text in tokens:
        if kind == "heading":
            flush_section()
            is_page_title_h1 = (
                normalized_title
                and (
                    text.lower() == normalized_title
                    or normalized_title.startswith(text.lower())
                )
            )
            current_heading = "Overview" if is_page_title_h1 else text
        elif kind == "bullet":
            if current_heading is None:
                current_heading = "Overview"
            current_lines.append(f"- {text}")
        else:
            if current_heading is None:
                current_heading = "Overview"
            if not current_lines and current_heading and text.lower() == current_heading.lower():
                continue
            current_lines.append(text)

    flush_section()

    sections: list[PageSection] = []
    seen: set[tuple[str, str]] = set()
    seen_headings_content: dict[str, str] = {}

    for heading, lines in raw_sections:
        formatted_blocks: list[str] = []
        bullet_group: list[str] = []

        for line in lines:
            if line.startswith("- "):
                bullet_group.append(line)
            else:
                if bullet_group:
                    formatted_blocks.append("\n".join(bullet_group))
                    bullet_group = []
                formatted_blocks.append(line)
        if bullet_group:
            formatted_blocks.append("\n".join(bullet_group))

        content = "\n\n".join(formatted_blocks).strip()
        if not content:
            continue

        key = (heading.lower(), content)
        if key in seen:
            continue

        prev_content = seen_headings_content.get(heading.lower())
        if prev_content is not None and (content == prev_content or content in prev_content):
            continue

        seen.add(key)
        seen_headings_content[heading.lower()] = content
        sections.append(PageSection(heading=heading, content=content))

    return sections


def _extract_prosemirror_text(node: Any) -> str:
    """Flattens a Luma/ProseMirror JSON document tree into clean multi-paragraph text."""
    if not node:
        return ""
    if isinstance(node, str):
        return _clean_text(node)
    if not isinstance(node, dict):
        return ""

    node_type = str(node.get("type") or "").lower()
    if node_type == "text":
        txt = str(node.get("text") or "")
        for mark in node.get("marks") or []:
            if isinstance(mark, dict) and mark.get("type") == "link":
                href = (mark.get("attrs") or {}).get("href")
                if href and href not in txt and str(href).startswith(("http://", "https://")):
                    txt = f"{txt} ({href})" if txt.strip() else str(href)
        return txt
    if node_type == "hard_break":
        return "\n"

    children = node.get("content") or []
    rendered_children = [_extract_prosemirror_text(child) for child in children]
    rendered_children = [c for c in rendered_children if c]

    if node_type in ("paragraph", "heading", "blockquote"):
        return _clean_text("".join(rendered_children))
    if node_type == "list_item":
        body = "\n".join(rendered_children).strip()
        return f"- {body}" if body else ""
    if node_type in ("bullet_list", "ordered_list"):
        return "\n".join(rendered_children)
    if node_type == "doc":
        return "\n\n".join(rendered_children)
    return "\n".join(rendered_children)


def _extract_luma_initial_data_sections(data: Any) -> tuple[str, list[PageSection]]:
    """Extracts structured event description, FAQs, schedule, tickets, and address from Luma __NEXT_DATA__."""
    title = ""
    sections: list[PageSection] = []
    if not isinstance(data, dict):
        return title, sections

    initial_data = (
        data.get("props", {})
        .get("pageProps", {})
        .get("initialData", {})
        .get("data")
    )
    if not isinstance(initial_data, dict):
        return title, sections

    event_obj = initial_data.get("event") if isinstance(initial_data.get("event"), dict) else {}
    if isinstance(event_obj.get("name"), str) and event_obj["name"].strip():
        title = _clean_text(event_obj["name"])

    desc_text = ""
    mirror = initial_data.get("description_mirror")
    if isinstance(mirror, dict):
        desc_text = _extract_prosemirror_text(mirror).strip()
    if not desc_text:
        raw_desc = initial_data.get("description") or event_obj.get("description")
        if isinstance(raw_desc, str) and raw_desc.strip():
            desc_text = _clean_text(raw_desc)
    if desc_text:
        sections.append(PageSection(heading="About Event", content=desc_text))

    geo = event_obj.get("geo_address_info")
    if isinstance(geo, dict):
        loc_parts = [
            _clean_text(str(geo.get(k)))
            for k in ("address", "full_address", "city_state", "country")
            if geo.get(k)
        ]
        loc_parts = [p for i, p in enumerate(loc_parts) if p and p not in loc_parts[:i]]
        if loc_parts:
            sections.append(PageSection(heading="Location", content="\n".join(loc_parts)))

    faqs = initial_data.get("faqs")
    if isinstance(faqs, list) and faqs:
        faq_lines: list[str] = []
        for faq in faqs[:15]:
            if not isinstance(faq, dict):
                continue
            q = _clean_text(str(faq.get("question") or ""))
            ans_node = faq.get("answer_mirror") or faq.get("answer")
            a = _extract_prosemirror_text(ans_node) if isinstance(ans_node, dict) else _clean_text(str(ans_node or ""))
            if q or a:
                faq_lines.append(f"Q: {q}\nA: {a}".strip() if q else a)
        if faq_lines:
            sections.append(PageSection(heading="FAQs", content="\n\n".join(faq_lines)))

    sessions = initial_data.get("sessions")
    if isinstance(sessions, list) and sessions:
        session_lines: list[str] = []
        for sess in sessions[:25]:
            if not isinstance(sess, dict):
                continue
            s_name = _clean_text(str(sess.get("name") or sess.get("title") or ""))
            s_start = str(sess.get("start_at") or "").strip()
            s_line = " - ".join(part for part in (s_name, s_start) if part)
            if s_line:
                session_lines.append(s_line)
        if session_lines:
            sections.append(PageSection(heading="Schedule", content="\n".join(session_lines)))

    tickets = initial_data.get("ticket_types")
    if isinstance(tickets, list) and tickets:
        ticket_lines: list[str] = []
        for tk in tickets[:15]:
            if not isinstance(tk, dict):
                continue
            t_name = _clean_text(str(tk.get("name") or ""))
            if not t_name:
                continue
            cents = tk.get("cents")
            if tk.get("is_free") is True or cents == 0:
                price_label = "Free"
            elif isinstance(cents, (int, float)) and cents > 0:
                currency = str(tk.get("currency") or "usd").upper()
                price_label = f"{currency} {cents / 100:.2f}"
            else:
                price_label = ""
            ticket_lines.append(f"{t_name} ({price_label})" if price_label else t_name)
        if ticket_lines:
            sections.append(PageSection(heading="Tickets", content="\n".join(ticket_lines)))

    return title, sections


def _ld_types(item: dict[str, Any]) -> set[str]:
    raw_type = item.get("@type")
    if isinstance(raw_type, list):
        return {str(t).strip().lower() for t in raw_type if t}
    if isinstance(raw_type, str) and raw_type.strip():
        return {raw_type.strip().lower()}
    return set()


def _is_slug_redirect(initial_url: str, final_url: str) -> bool:
    if not initial_url or not final_url:
        return False
    def _norm(u: str) -> str:
        return re.sub(r"^https?://(?:www\.)?lu\.ma/", "https://luma.com/", event_url_key(u))
    return _norm(initial_url) != _norm(final_url)


def _strip_title_tags(title: str) -> str:
    stripped = re.sub(r"\[[^\]]{1,30}\]", " ", title or "")
    return re.sub(r"\s*&\s*", " and ", stripped)


def _event_titles_match(
    expected_name: str,
    candidate_name: str,
    *,
    allow_redirected_core: bool = False,
) -> bool:
    expected = event_name_key(_strip_title_tags(expected_name)) or event_name_key(expected_name)
    candidate = event_name_key(_strip_title_tags(candidate_name)) or event_name_key(candidate_name)
    if not expected or not candidate:
        return False
    if expected == candidate or f" {expected} " in f" {candidate} " or f" {candidate} " in f" {expected} ":
        if expected == candidate or f" {expected} " in f" {candidate} ":
            return True
        cand_tokens = candidate.split()
        if (len(cand_tokens) >= 3 and len(candidate) >= 15) or len(set(cand_tokens) - _GENERIC_TITLE_WORDS) >= 2:
            return True
    exp_core = set(expected.split()) - _GENERIC_TITLE_WORDS
    cand_core = set(candidate.split()) - _GENERIC_TITLE_WORDS
    if exp_core and cand_core:
        overlap = exp_core & cand_core
        if len(overlap) >= 2 and len(overlap) / max(len(exp_core), len(cand_core)) >= 0.75:
            return True
    if allow_redirected_core:
        for segment in re.split(r"[:\-–—|]+", expected_name or ""):
            seg_key = event_name_key(segment)
            seg_tokens = seg_key.split()
            if (
                len(seg_tokens) >= 2
                and len(seg_key) >= 12
                and len(set(seg_tokens) - _GENERIC_TITLE_WORDS) >= 2
                and f" {seg_key} " in f" {candidate} "
                and not (expected.startswith(seg_key) and candidate.startswith(seg_key))
            ):
                return True
    return False


def _iso_utc_date_candidates(raw_dt: Any) -> set[datetime.date]:
    """Returns calendar dates an explicit timezone-aware ISO timestamp can represent across UTC-12..UTC+14."""
    if not isinstance(raw_dt, str):
        return set()
    text = raw_dt.strip()
    if not re.search(r"T\d{2}:\d{2}.*(?:Z|[+-]\d{2}:?\d{2})$", text, re.IGNORECASE):
        return set()
    try:
        normalized = re.sub(r"z$", "+00:00", text, flags=re.IGNORECASE)
        dt = datetime.datetime.fromisoformat(normalized)
    except ValueError:
        return set()
    if dt.tzinfo is None:
        return set()
    utc_dt = dt.astimezone(datetime.timezone.utc)
    return {(utc_dt + datetime.timedelta(hours=offset)).date() for offset in range(-12, 15)}


def _record_raw_start_dt(record: dict[str, Any]) -> Any:
    raw = record.get("__raw_json__")
    if not isinstance(raw, dict):
        return None
    for key in ("startDate", "start_at", "startTime", "start_time", "startAt", "starts_at"):
        if raw.get(key):
            return raw[key]
    return None


def _record_matches_expected_date(
    record: dict[str, Any],
    expected_date: datetime.date,
    *,
    allow_redirect_day_shift: bool = False,
) -> bool:
    rec_date = _to_db_date(record.get("Date"))
    if rec_date == expected_date:
        return True
    if expected_date in _iso_utc_date_candidates(_record_raw_start_dt(record)):
        return True
    if allow_redirect_day_shift and rec_date is not None and abs((rec_date - expected_date).days) <= 1:
        return True
    return False


def _extract_embedded_json_sections(
    soup: BeautifulSoup, expected_name: str = "", *, redirected_event: bool = False,
) -> tuple[str, list[PageSection]]:
    """Extracts structured event content from BOTH JSON-LD and __NEXT_DATA__."""
    title = ""
    sections: list[PageSection] = []
    seen_headings: set[str] = set()

    def _add_section(sec: PageSection) -> None:
        key = sec.heading.strip().lower()
        if not sec.content.strip():
            return
        if key in seen_headings:
            return
        seen_headings.add(key)
        sections.append(sec)

    ld_items: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = (script.string or "").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        items = payload if isinstance(payload, list) else [payload]
        if isinstance(payload, dict) and isinstance(payload.get("@graph"), list):
            items = [*items, *payload["@graph"]]
        for item in items:
            if isinstance(item, dict):
                ld_items.append(item)

    # Process Event items before generic items so Organization/WebSite nodes do not steal title/Description.
    ld_items.sort(key=lambda item: 0 if any("event" in t for t in _ld_types(item)) else 1)

    for item in ld_items:
        types = _ld_types(item)
        if expected_name and any("event" in t for t in types) and not _event_titles_match(
            expected_name, str(item.get("name") or item.get("headline") or item.get("title") or ""),
            allow_redirected_core=redirected_event,
        ):
            continue
        if "faqpage" in types and isinstance(item.get("mainEntity"), list):
            pairs = []
            for question in item["mainEntity"]:
                if not isinstance(question, dict) or not isinstance(question.get("acceptedAnswer"), dict):
                    continue
                label, answer = question.get("name"), question["acceptedAnswer"].get("text")
                if isinstance(label, str) and isinstance(answer, str) and label.strip() and answer.strip():
                    text = BeautifulSoup(answer, "html.parser").get_text(" ", strip=True)
                    pairs.append(f"{_clean_text(label)}\n{_clean_text(text)}")
            _add_section(PageSection(heading="FAQs", content="\n\n".join(pairs)))
        if types and types <= _NON_CONTENT_LD_TYPES:
            continue
        if not title and isinstance(item.get("name"), str):
            title = _clean_text(item["name"])
        desc = item.get("description")
        if isinstance(desc, str) and desc.strip():
            _add_section(PageSection(heading="Description", content=_clean_text(desc)))
        loc = item.get("location")
        if isinstance(loc, dict):
            loc_parts = []
            if isinstance(loc.get("name"), str):
                loc_parts.append(loc["name"])
            addr = loc.get("address")
            if isinstance(addr, dict):
                addr_vals = [
                    str(addr.get(k))
                    for k in ("streetAddress", "addressLocality", "addressRegion", "addressCountry")
                    if addr.get(k)
                ]
                if addr_vals:
                    loc_parts.append(", ".join(addr_vals))
            if loc_parts:
                _add_section(PageSection(heading="Location", content="\n".join(loc_parts)))

    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and next_data.string:
        try:
            data = json.loads(next_data.string)
        except json.JSONDecodeError:
            return title, sections

        luma_title, luma_sections = _extract_luma_initial_data_sections(data)
        if not title and luma_title:
            title = luma_title
        for sec in luma_sections:
            # Avoid keeping duplicate generic JSON-LD Description if rich ProseMirror About Event exists.
            if sec.heading == "About Event" and "description" in seen_headings:
                sections = [s for s in sections if s.heading.lower() != "description"]
                seen_headings.discard("description")
            _add_section(sec)

        if not luma_sections and not sections:
            collected: list[str] = []

            def scan(obj: Any, depth: int = 0) -> None:
                if depth > 8 or len(collected) >= 10:
                    return
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k in ("name", "title") and not title and isinstance(v, str) and len(v) < 200:
                            title_candidate = _clean_text(v)
                            if title_candidate:
                                collected.append(f"{k}: {title_candidate}")
                        elif k in ("description", "summary", "about", "bio") and isinstance(v, str) and len(v.strip()) > 20:
                            collected.append(v.strip())
                        else:
                            scan(v, depth + 1)
                elif isinstance(obj, list):
                    for item in obj[:20]:
                        scan(item, depth + 1)

            scan(data)
            if collected:
                _add_section(PageSection(heading="Page Content", content="\n\n".join(collected)))

    return title, sections


def _merge_dom_and_json_sections(
    dom_sections: list[PageSection],
    json_sections: list[PageSection],
) -> list[PageSection]:
    """Merges missing semantic JSON sections (description, location, FAQs) without duplicating DOM text."""
    if not json_sections:
        return dom_sections
    if not dom_sections:
        return json_sections

    merged = list(dom_sections)
    dom_text_norm = " ".join(s.content.lower() for s in dom_sections)
    dom_headings = {s.heading.strip().lower() for s in dom_sections}

    for jsec in json_sections:
        h_lower = jsec.heading.strip().lower()
        if h_lower == "page content" and sum(len(s.content) for s in dom_sections) >= 180:
            continue
        if h_lower in dom_headings:
            continue
        snippet = " ".join(jsec.content.lower().split())[:80]
        if snippet and len(snippet) >= 24 and snippet in dom_text_norm:
            continue
        if h_lower in ("about event", "description") and any(
            existing_h in ("about event", "about the event", "description")
            for existing_h in dom_headings
        ):
            continue
        merged.append(jsec)
        dom_headings.add(h_lower)

    return merged


def _detail_event_records(soup: BeautifulSoup, url: str) -> list[dict[str, Any]]:
    records = _extract_json_ld(soup, url, events_only=True)
    next_data = soup.find("script", id="__NEXT_DATA__")
    if not next_data or not next_data.string:
        return records

    def scan(node: Any, depth: int = 0) -> None:
        if depth > 7:
            return
        if isinstance(node, list):
            for child in node[:25]:
                scan(child, depth + 1)
            return
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            if key in ("event", "eventDetails", "event_details") and isinstance(value, dict):
                merged = dict(value)
                if isinstance(node.get("hosts"), list) and node["hosts"] and isinstance(node["hosts"][0], dict):
                    merged.setdefault("host", node["hosts"][0])
                for extra_key in ("ticket_info", "registration_availability", "timezone"):
                    if extra_key in node and extra_key not in merged:
                        merged[extra_key] = node[extra_key]
                record = _read_structured_event(merged, url)
                if record.get("Name"):
                    records.append(record)
            else:
                scan(value, depth + 1)

    try:
        scan(json.loads(next_data.string))
    except json.JSONDecodeError:
        pass
    return records


def _registration_destination(root: Tag, url: str) -> str | None:
    """Find the single explicit event registration link in a registration section."""
    links: set[str] = set()
    for heading in root.find_all(_HEADING_TAGS):
        if event_name_key(heading.get_text(" ", strip=True)) not in _REGISTRATION_HEADINGS:
            continue
        section = heading.parent
        if not section or section.find_all(_HEADING_TAGS, limit=2) != [heading]:
            continue
        for anchor in section.select("a[href]"):
            if anchor.has_attr("hidden") or anchor.find_parent(attrs={"hidden": True}):
                continue
            label = _clean_text(anchor.get_text(" ", strip=True))
            if _REGISTRATION_ACTION.fullmatch(label):
                link = resolve_event_detail_link(anchor.get("href"), url, label)
                if link and _is_slug_redirect(url, link):
                    links.add(link)
    return links.pop() if len(links) == 1 else None


def extract_page_details(
    html: str,
    url: str,
    expected_name: str = "",
    expected_date: Any = None,
    *,
    redirected_event: bool = False,
) -> PageDetails:
    """Parses HTML into page title and dynamic heading/content sections."""
    try:
        soup = BeautifulSoup(html or "", "lxml")
    except Exception:
        soup = BeautifulSoup(html or "", "html.parser")

    title = ""
    if soup.title and soup.title.string:
        title = _clean_text(soup.title.string)
    if not title:
        og_title = soup.find("meta", attrs={"property": "og:title"})
        if og_title and og_title.get("content"):
            title = _clean_text(str(og_title["content"]))

    json_title, json_sections = _extract_embedded_json_sections(soup, expected_name, redirected_event=redirected_event)
    if not title and json_title:
        title = json_title

    root = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.find("article") or soup.body or soup
    expected = event_name_key(expected_name)
    date = _to_db_date(expected_date)
    structured = _detail_event_records(soup, url)
    named = [
        record
        for record in structured
        if expected and _event_titles_match(expected_name, str(record.get("Name") or ""), allow_redirected_core=redirected_event)
    ]
    if not expected and len(structured) == 1:
        named = structured
    dated = [
        record
        for record in named
        if date and _record_matches_expected_date(record, date, allow_redirect_day_shift=redirected_event)
    ]
    undated = [record for record in named if not _to_db_date(record.get("Date"))]
    wrong_occurrence = bool(date and named and not dated and not undated)
    candidates = dated or (undated if date else named)
    fields: dict[str, str] = {}
    structured_name = None
    if candidates:
        structured_name = candidates[0].get("Name")
        for key, field in (("Name", "event_name"), ("Date", "event_date"), ("Time", "event_time"),
                           ("Host", "host_name"), ("Host Link", "host_link"), ("Location", "location"),
                           ("Registration_status", "registration_status")):
            values = {item[key] for item in candidates if item.get(key)}
            if len(values) == 1:
                val = values.pop()
                if field == "event_date" and date and _to_db_date(val) != date:
                    continue
                if field == "event_time" and date and any(
                    _to_db_date(item.get("Date")) != date and _iso_utc_date_candidates(_record_raw_start_dt(item))
                    for item in candidates
                ):
                    continue
                fields[field] = val
        if "host_link" in fields and "host_name" not in fields:
            linked_names = {item["Host"] for item in candidates
                            if item.get("Host") and item.get("Host Link") == fields["host_link"]}
            if len(linked_names) == 1:
                fields["host_name"] = linked_names.pop()

    heading = root.find("h1")
    heading_name = _clean_text(heading.get_text(" ", strip=True)) if heading else ""
    heading_matches = bool(
        expected and _event_titles_match(expected_name, heading_name, allow_redirected_core=redirected_event)
    )
    if expected and len(structured) == 1 and structured[0].get("Name") and not named and not heading_matches:
        wrong_occurrence = True
    start = soup.select_one('[itemprop="startDate"][datetime], [itemprop="startDate"][content], meta[property="event:start_time"]')
    identified_by_markup = bool(not expected and heading_name and start)
    registration_destination = None
    if heading_matches or candidates or identified_by_markup:
        if heading_matches or identified_by_markup:
            fields.setdefault("event_name", heading_name)
        if start:
            raw_start = start.get("datetime") or start.get("content")
            start_date, start_time = _format_iso_datetime(raw_start)
            parsed_start = _to_db_date(start_date)
            matches_start = parsed_start in (None, date) or (date and date in _iso_utc_date_candidates(raw_start))
            if date and not matches_start and not dated:
                wrong_occurrence = True
            if start_date and (not date or parsed_start == date):
                fields.setdefault("event_date", start_date)
            if start_time and (not date or parsed_start == date):
                fields.setdefault("event_time", start_time)
        organizer = root.select_one('[itemprop="organizer"]')
        if organizer:
            host = organizer.select_one('[itemprop="name"]') or organizer
            host_name = _clean_text(str(host.get("content") or host.get_text(" ", strip=True)))
            if host_name:
                fields.setdefault("host_name", host_name)
            anchor = organizer.select_one('a[itemprop="url"][href]')
            host_link = resolve_event_link(anchor.get("href"), url) if anchor else None
            if host_link:
                fields.setdefault("host_link", host_link)
        if not wrong_occurrence and (heading_matches or candidates or identified_by_markup or not heading_name):
            registration_destination = _registration_destination(root, url)
    _remove_noise(root)

    tokens = _extract_tokens(root)
    sections = _tokens_to_sections(tokens, title)

    total_chars = sum(len(s.content) for s in sections)
    if total_chars < 40 and json_sections:
        sections = json_sections
    elif json_sections:
        sections = _merge_dom_and_json_sections(sections, json_sections)

    if not sections:
        meta_desc = soup.find("meta", attrs={"property": "og:description"}) or soup.find(
            "meta", attrs={"name": "description"}
        )
        if meta_desc and meta_desc.get("content"):
            cleaned_meta = _clean_text(str(meta_desc["content"]))
            if cleaned_meta:
                sections.append(PageSection(heading="Overview", content=cleaned_meta))

    if candidates or heading_matches or identified_by_markup:
        for section in sections:
            heading_key = event_name_key(section.heading)
            if heading_key in ("location", "venue", "address") and section.content.strip():
                fields.setdefault("location", " ".join(section.content.split()))
            elif heading_key in _REGISTRATION_HEADINGS:
                status = detect_registration_status(section.content)
                if status:
                    fields.setdefault("registration_status", status)

    return EventPageDetails(
        url=url,
        title=title,
        fetch_status="ok" if (sections or title) else "empty",
        sections=sections,
        event_fields=fields,
        registration_destination=registration_destination,
        verified_event=bool((structured_name or identified_by_markup) and not wrong_occurrence),
        wrong_occurrence=wrong_occurrence,
    )


def format_event_information(details: PageDetails) -> str:
    """Formats structured PageDetails into readable section text for PostgreSQL storage."""
    parts: list[str] = []
    if details.title:
        parts.append(f"Page Title: {details.title}")
    for sec in details.sections:
        if not _section_error(sec):
            parts.append(f"## {sec.heading}\n{sec.content}")
    if isinstance(details, EventPageDetails) and details.registration_destination:
        parts.append(f"## Registration link\n{details.registration_destination}")
    if not parts:
        return "No additional sections extracted."
    return "\n\n".join(parts)


def _section_error(section: PageSection) -> str | None:
    for value in (section.heading.strip(), section.content.strip()):
        status = detail_error(value)
        if status:
            return status
        if _MISSING_PAGE_RE.match(value):
            return "Could not fetch: page not found"
        if _ERROR_PAGE_RE.match(value):
            return "Could not fetch: error page"
    return None


def _detail_outcome(
    details: PageDetails,
    html: str = "",
    expected_name: str = "",
    *,
    redirected_event: bool = False,
) -> str:
    title = details.title.strip()
    if status := detail_error(title):
        return status
    if _MISSING_PAGE_RE.match(title):
        return "Could not fetch: page not found"
    if _ERROR_PAGE_RE.match(title):
        return "Could not fetch: error page"
    checked_sections = [(section, _section_error(section)) for section in details.sections]
    clean_sections = ((section.heading, section.content) for section, error in checked_sections if not error)
    meaningful = has_meaningful_details(clean_sections, title, expected_name)
    if not meaningful:
        errors = {error for _, error in checked_sections if error}
        for status in ("Could not fetch: HTTP 429", "Could not fetch: page not found", "Could not fetch: error page"):
            if status in errors:
                return status
    if isinstance(details, EventPageDetails) and (details.wrong_occurrence or (not expected_name and not details.verified_event)):
        return "Could not fetch: no matching event details"
    if not meaningful:
        return "Could not fetch: no meaningful event details"
    name = event_name_key(expected_name)
    if name and not _event_titles_match(expected_name, details.title, allow_redirected_core=redirected_event):
        soup = BeautifulSoup(html, "html.parser")
        headings = soup.select("h1")
        labels = [tag.get_text(" ", strip=True) for tag in headings or soup.select("h2, h3")]
        meta = soup.find("meta", attrs={"property": "og:title"})
        if meta:
            labels.append(str(meta.get("content", "")))
        if not headings:
            json_title, _ = _extract_embedded_json_sections(soup, expected_name, redirected_event=redirected_event)
            labels.append(json_title)
        if not any(
            _event_titles_match(expected_name, label, allow_redirected_core=redirected_event)
            for label in labels
        ):
            return "Could not fetch: no matching event details"
    return "ok"


def parse_event_information(raw_text: str | None, url: str = "") -> PageDetails:
    """Parses stored `event_information` text back into PageDetails for per-record exports."""
    if not raw_text or not raw_text.strip():
        return PageDetails(url=url, title="", fetch_status="skipped", sections=[])

    title = ""
    sections: list[PageSection] = []
    blocks = raw_text.strip().split("\n\n")
    current_heading: str | None = None
    current_paras: list[str] = []

    def flush() -> None:
        nonlocal current_heading, current_paras
        if current_heading and current_paras:
            sections.append(PageSection(heading=current_heading, content="\n\n".join(current_paras)))
        current_heading = None
        current_paras = []

    for block in blocks:
        lines = block.splitlines()
        if not lines:
            continue
        first = lines[0].strip()
        if first.startswith("Page Title:") and not title and not sections and current_heading is None:
            title = first[len("Page Title:"):].strip()
            continue
        if first.startswith("## "):
            flush()
            current_heading = first[3:].strip() or "Details"
            rest = "\n".join(lines[1:]).strip()
            if rest:
                current_paras.append(rest)
        elif current_heading is not None:
            current_paras.append(block.strip())
        else:
            current_heading = "Overview"
            current_paras.append(block.strip())

    flush()
    return PageDetails(
        url=url,
        title=title,
        fetch_status="ok" if (sections or title) else "empty",
        sections=sections,
    )


def _needs_browser_fallback(html: str, details: PageDetails) -> bool:
    total_chars = sum(len(s.content) for s in details.sections)
    lower = (html or "").lower()
    has_spa_marker = any(
        marker in lower
        for marker in (
            "enable javascript",
            "you need to enable javascript",
            'id="__next"',
            'id="root"',
            'id="app"',
            "data-reactroot",
        )
    )
    has_body_section = any(
        s.heading.strip().lower() in ("about event", "about the event", "description", "details", "page content", "about")
        and len(s.content.strip()) >= 40
        for s in details.sections
    )
    if has_spa_marker and (
        total_chars < 240
        or len(details.sections) <= 1
        or (not has_body_section and total_chars < 360)
    ):
        return True
    if total_chars >= 120:
        return False
    return has_spa_marker or total_chars == 0


_MAX_INLINE_RETRY_DELAY = 65.0
_RATE_LIMIT_STATUS = "Could not fetch: HTTP 429"


class _RateLimitDeferred(Exception):
    pass


class _HostRateLimiter:
    """Coordinates per-host concurrency, adaptive spacing, and shared 429 cooldowns."""

    def __init__(
        self,
        per_host_concurrency: int = 2,
        min_interval_seconds: float = 0.45,
        host_counts: dict[str, int] | None = None,
        rate_limit_deadlines: dict[str, float] | None = None,
    ) -> None:
        self._per_host_concurrency = max(1, per_host_concurrency)
        self._min_interval = max(0.0, min_interval_seconds)
        self._host_counts = host_counts or {}
        self._state_lock = asyncio.Lock()
        self._host_sems: dict[str, asyncio.Semaphore] = {}
        self._host_intervals: dict[str, float] = {}
        self._next_allowed_at: dict[str, float] = {}
        self._rate_limit_deadlines = rate_limit_deadlines if rate_limit_deadlines is not None else {}
        self._last_backoff_at: dict[str, float] = {}

    @staticmethod
    def _host_key(url: str) -> str:
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if host in ("lu.ma", "luma.com"):
            return "luma.com"
        return host or "default"

    def _base_interval(self, key: str) -> float:
        count = self._host_counts.get(key, 0)
        if key == "luma.com" and count >= 6:
            return max(self._min_interval, 0.95)
        if count >= 12:
            return max(self._min_interval, 0.85)
        return self._min_interval

    def _host_concurrency(self, key: str) -> int:
        count = self._host_counts.get(key, 0)
        if (key == "luma.com" and count >= 6) or count >= 12:
            return 1
        return self._per_host_concurrency

    async def acquire(self, url: str) -> asyncio.Semaphore:
        key = self._host_key(url)
        async with self._state_lock:
            sem = self._host_sems.get(key)
            if sem is None:
                sem = asyncio.Semaphore(self._host_concurrency(key))
                self._host_sems[key] = sem
        await sem.acquire()
        try:
            await self._wait_turn(key)
        except BaseException:
            sem.release()
            raise
        return sem

    async def _wait_turn(self, key: str) -> None:
        while True:
            async with self._state_lock:
                now = asyncio.get_running_loop().time()
                ready_at = max(self._next_allowed_at.get(key, 0.0), self._rate_limit_deadlines.get(key, 0.0))
                if now >= ready_at:
                    interval = self._host_intervals.get(key, self._base_interval(key))
                    self._next_allowed_at[key] = now + interval
                    return
                delay = ready_at - now
                if delay > _MAX_INLINE_RETRY_DELAY:
                    raise _RateLimitDeferred
            await asyncio.sleep(delay)

    async def backoff(self, url: str, delay_seconds: float, *, is_rate_limit: bool = True) -> None:
        key = self._host_key(url)
        async with self._state_lock:
            now = asyncio.get_running_loop().time()
            current_ready = self._next_allowed_at.get(key, now)
            self._next_allowed_at[key] = max(current_ready, now + max(0.5, delay_seconds))
            if is_rate_limit:
                self._rate_limit_deadlines[key] = max(self._rate_limit_deadlines.get(key, 0.0), now + delay_seconds)
            if is_rate_limit and now >= self._last_backoff_at.get(key, -1.0) + 1.0:
                self._last_backoff_at[key] = now
                cur_interval = self._host_intervals.get(key, self._base_interval(key))
                self._host_intervals[key] = min(6.0, max(cur_interval * 1.6, 1.5))

    async def record_success(self, url: str) -> None:
        key = self._host_key(url)
        async with self._state_lock:
            cur_interval = self._host_intervals.get(key)
            if cur_interval is None:
                return
            floor = max(self._base_interval(key), 1.15)
            if cur_interval > floor:
                self._host_intervals[key] = max(floor, cur_interval * 0.92)


def _retry_after_seconds(exc: httpx.HTTPStatusError, attempt: int) -> float:
    raw = (exc.response.headers.get("retry-after") or "").strip()
    if raw:
        try:
            seconds = float(raw)
            if math.isfinite(seconds) and seconds >= 0:
                return seconds
        except ValueError:
            try:
                dt = parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                delta = (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
                return max(0.0, delta)
            except (TypeError, ValueError, OverflowError):
                pass
    if exc.response.status_code == 429:
        base = min(45.0, 5.0 * (2 ** attempt))
        return base + random.uniform(0.3, 1.2)
    base = min(20.0, 2.5 * (2 ** attempt))
    return base + random.uniform(0.2, 0.8)


def _raise_for_soft_rate_limit(outcome: str, url: str) -> None:
    if outcome == _RATE_LIMIT_STATUS:
        httpx.Response(429, request=httpx.Request("GET", url)).raise_for_status()


async def _fetch_html_httpx(
    url: str,
    client: httpx.AsyncClient | None = None,
) -> tuple[str, str]:
    """Fetches URL with redirect validation and timeout. Reuses shared AsyncClient when supplied."""
    current_url = await asyncio.to_thread(validate_url, url)

    async def _run(c: httpx.AsyncClient) -> tuple[str, str]:
        nonlocal current_url
        for _ in range(6):
            resp = await c.get(current_url)
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    break
                next_url = urljoin(current_url, location)
                current_url = await asyncio.to_thread(validate_url, next_url)
                continue
            resp.raise_for_status()
            content_type = (resp.headers.get("content-type") or "").lower()
            if (
                content_type
                and "html" not in content_type
                and "xml" not in content_type
                and "text/" not in content_type
            ):
                raise ValueError(f"Unsupported content type: {content_type.split(';')[0]}")
            return current_url, resp.text
        raise ValueError("Too many redirects")

    if client is not None:
        return await _run(client)

    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*"}
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(PAGE_FETCH_TIMEOUT_SECONDS),
        follow_redirects=False,
        headers=headers,
    ) as temp_client:
        return await _run(temp_client)


class _SharedBrowserPool:
    """Lazily launches and shares ONE Playwright Chromium browser across concurrent fallback fetches."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pw = None
        self._browser = None
        self._unavailable_reason: str | None = None

    async def get_browser(self):
        if self._unavailable_reason:
            raise RuntimeError(self._unavailable_reason)
        if self._browser is not None:
            return self._browser
        async with self._lock:
            if self._unavailable_reason:
                raise RuntimeError(self._unavailable_reason)
            if self._browser is not None:
                return self._browser
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                self._unavailable_reason = "browser not installed"
                raise RuntimeError("browser not installed") from exc

            self._pw = await async_playwright().start()
            try:
                self._browser = await self._pw.chromium.launch(headless=True)
            except Exception as exc:
                msg = str(exc).lower()
                await self._pw.stop()
                self._pw = None
                if "executable doesn't exist" in msg or "playwright install" in msg or "browser" in msg:
                    self._unavailable_reason = "browser not installed"
                    raise RuntimeError("browser not installed") from exc
                raise
            return self._browser

    async def close(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None


async def _fetch_html_playwright(
    url: str,
    browser_pool: _SharedBrowserPool | None = None,
    expected_name: str = "",
) -> tuple[str, str]:
    """Renders a JS page using a shared or temporary Playwright Chromium browser."""
    owns_pool = browser_pool is None
    pool = browser_pool or _SharedBrowserPool()
    try:
        browser = await pool.get_browser()
        context = await browser.new_context(user_agent=USER_AGENT)
        try:
            page = await context.new_page()

            async def _route_handler(route: Any) -> None:
                req_url = route.request.url
                if req_url.startswith(("http://", "https://")):
                    try:
                        validate_url(req_url, resolve_dns=False)
                    except UnsafeURLError:
                        await route.abort()
                        return
                await route.continue_()

            await page.route("**/*", _route_handler)
            navigation = await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=int(PAGE_FETCH_TIMEOUT_SECONDS * 1000),
            )
            if navigation and navigation.status >= 400:
                httpx.Response(navigation.status, headers=navigation.headers,
                               request=httpx.Request("GET", navigation.url)).raise_for_status()
            init_state = await page.evaluate("""() => ({
                title: document.title || '',
                h1: Array.from(document.querySelectorAll('h1')).map(el => (el.innerText || '').trim()).join(' '),
            })""")
            try:
                await page.wait_for_selector(
                    "main, article, [class*='content-card'], [class*='description'], h1, h2",
                    timeout=5000,
                )
            except Exception:
                pass
            # Wait for client-side SPA routes (e.g. #root / #__next) to replace generic shell HTML.
            expected_tokens = [tok for tok in event_name_key(expected_name).split() if tok not in _GENERIC_TITLE_WORDS]
            expected_probe = " ".join(expected_tokens[-3:]) if expected_tokens else ""
            try:
                await page.wait_for_function(
                    """({ initTitle, initH1, expectedProbe }) => {
                        const hasSpaRoot = Boolean(document.querySelector('#root, #app, #__next, [data-reactroot]'));
                        if (!hasSpaRoot) return true;
                        const ldScripts = Array.from(document.querySelectorAll('script[type="application/ld+json"]'));
                        if (ldScripts.some(s => (s.textContent || '').includes('"Event"'))) return true;
                        const curTitle = (document.title || '').trim();
                        const curH1 = Array.from(document.querySelectorAll('h1'))
                            .map(el => (el.innerText || '').trim())
                            .join(' ');
                        if (expectedProbe) {
                            const titleLow = curTitle.toLowerCase();
                            const h1Low = curH1.toLowerCase();
                            if (titleLow.includes(expectedProbe) || h1Low.includes(expectedProbe)) return true;
                        }
                        if (initTitle && curTitle && curTitle !== initTitle && curH1) return true;
                        if (initH1 && curH1 && curH1 !== initH1) return true;
                        return false;
                    }""",
                    arg={
                        "initTitle": (init_state or {}).get("title", ""),
                        "initH1": (init_state or {}).get("h1", ""),
                        "expectedProbe": expected_probe,
                    },
                    timeout=7000,
                )
            except Exception:
                pass
            try:
                await page.evaluate("""() => {
                    const expandPattern = /^(read|show|view|see)\\s+more$/i;
                    for (const btn of document.querySelectorAll('button, a[role="button"]')) {
                        const txt = (btn.innerText || '').trim();
                        if (!expandPattern.test(txt)) continue;
                        const rect = btn.getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0 && !btn.disabled) {
                            btn.click();
                        }
                    }
                }""")
            except Exception:
                pass
            try:
                await page.evaluate("""() => {
                    const el = document.body || document.documentElement;
                    if (el && el.scrollHeight) {
                        window.scrollTo(0, Math.floor(el.scrollHeight * 0.5));
                    }
                }""")
                await page.wait_for_timeout(300)
                await page.evaluate("""() => {
                    const el = document.body || document.documentElement;
                    if (el && el.scrollHeight) {
                        window.scrollTo(0, el.scrollHeight);
                    }
                }""")
                await page.wait_for_timeout(300)
            except Exception:
                pass
            try:
                await page.wait_for_load_state("networkidle", timeout=3500)
            except Exception:
                pass
            html = await page.content()
            final_url = page.url or url
            await asyncio.to_thread(validate_url, final_url)
            return final_url, html
        finally:
            await context.close()
    finally:
        if owns_pool:
            await pool.close()


async def fetch_page_details(
    url: str,
    http_client: httpx.AsyncClient | None = None,
    browser_pool: _SharedBrowserPool | None = None,
    browser_semaphore: asyncio.Semaphore | None = None,
    rate_limiter: _HostRateLimiter | None = None,
    expected_name: str = "",
    expected_date: Any = None,
    http_semaphore: asyncio.Semaphore | None = None,
) -> PageDetails:
    """Fetches a single URL (HTTP first, Playwright fallback on JS-only/403 pages) with 429 backoff."""
    cleaned_url = (url or "").strip()
    if not cleaned_url:
        return PageDetails(url="", title="", fetch_status="Could not fetch: missing registration link", sections=[])

    try:
        await asyncio.to_thread(validate_url, cleaned_url)
    except (UnsafeURLError, ValueError) as exc:
        return PageDetails(
            url=cleaned_url,
            title="",
            fetch_status=f"Could not fetch: invalid registration link ({exc})",
            sections=[],
        )

    last_error = "request failed"
    max_rate_limit_retries = max(PAGE_FETCH_RETRIES, 4)
    other_failures = 0
    rate_limit_failures = 0

    async def rate_limit_backoff(error: httpx.HTTPStatusError, attempt: int) -> float:
        delay = _retry_after_seconds(error, attempt)
        if rate_limiter is not None:
            await rate_limiter.backoff(cleaned_url, delay)
            response_url = str(error.request.url)
            if rate_limiter._host_key(response_url) != rate_limiter._host_key(cleaned_url):
                await rate_limiter.backoff(response_url, delay)
        return delay

    while True:
        host_sem: asyncio.Semaphore | None = None
        try:
            if rate_limiter is not None:
                host_sem = await rate_limiter.acquire(cleaned_url)
            try:
                if http_semaphore is not None:
                    async with http_semaphore:
                        final_url, html = await _fetch_html_httpx(cleaned_url, client=http_client)
                else:
                    final_url, html = await _fetch_html_httpx(cleaned_url, client=http_client)
            finally:
                if host_sem is not None:
                    host_sem.release()
                    host_sem = None

            redirected_event = _is_slug_redirect(cleaned_url, final_url)
            details = extract_page_details(
                html,
                final_url,
                expected_name,
                expected_date,
                redirected_event=redirected_event,
            )
            outcome = _detail_outcome(
                details,
                html,
                expected_name,
                redirected_event=redirected_event,
            )
            _raise_for_soft_rate_limit(outcome, final_url)

            if outcome != "ok" or _needs_browser_fallback(html, details):
                fallback_url = cleaned_url if outcome != "ok" else final_url
                try:
                    if rate_limiter is not None:
                        host_sem = await rate_limiter.acquire(cleaned_url)
                    try:
                        if browser_semaphore is not None:
                            async with browser_semaphore:
                                pw_url, pw_html = await _fetch_html_playwright(
                                    fallback_url,
                                    browser_pool=browser_pool,
                                    expected_name=expected_name,
                                )
                        else:
                            pw_url, pw_html = await _fetch_html_playwright(
                                fallback_url,
                                browser_pool=browser_pool,
                                expected_name=expected_name,
                            )
                    finally:
                        if host_sem is not None:
                            host_sem.release()
                            host_sem = None
                    pw_redirected = _is_slug_redirect(cleaned_url, pw_url)
                    pw_details = extract_page_details(
                        pw_html,
                        pw_url,
                        expected_name,
                        expected_date,
                        redirected_event=pw_redirected,
                    )
                    pw_outcome = _detail_outcome(
                        pw_details,
                        pw_html,
                        expected_name,
                        redirected_event=pw_redirected,
                    )
                    _raise_for_soft_rate_limit(pw_outcome, pw_url)
                    if pw_outcome == "ok" and (
                        outcome != "ok" or sum(len(s.content) for s in pw_details.sections)
                        > sum(len(s.content) for s in details.sections)
                    ):
                        details = pw_details
                        outcome = pw_outcome
                    elif isinstance(pw_details, EventPageDetails) and pw_details.verified_event and outcome != "ok":
                        details = pw_details
                        outcome = pw_outcome
                    elif pw_outcome == "Could not fetch: page not found" and outcome != "ok":
                        outcome = pw_outcome
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if status_code == 429:
                        if outcome != "ok":
                            raise
                        await rate_limit_backoff(exc, 0)
                    elif outcome != "ok" and status_code in (404, 410):
                        outcome = "Could not fetch: page not found"
                    elif outcome != "ok" and status_code >= 500:
                        raise
                except RuntimeError as exc:
                    if "browser not installed" in str(exc).lower() and not details.sections and not getattr(details, "verified_event", False):
                        return PageDetails(
                            url=cleaned_url,
                            title=details.title,
                            fetch_status="Could not fetch: browser not installed",
                            sections=[],
                        )
                except Exception as exc:
                    if not details.sections and not getattr(details, "verified_event", False):
                        last_error = str(exc) or "browser render failed"
                        other_failures += 1
                        if other_failures <= PAGE_FETCH_RETRIES:
                            await asyncio.sleep(0.5)
                            continue
                        return PageDetails(
                            url=cleaned_url,
                            title=details.title,
                            fetch_status=f"Could not fetch: {last_error}",
                            sections=[],
                        )

            details.fetch_status = outcome
            if rate_limiter is not None and outcome == "ok":
                await rate_limiter.record_success(cleaned_url)
            return details
        except _RateLimitDeferred:
            last_error = "HTTP 429"
            break
        except UnsafeURLError as exc:
            return PageDetails(
                url=cleaned_url,
                title="",
                fetch_status=f"Could not fetch: {exc}",
                sections=[],
            )
        except httpx.TimeoutException:
            last_error = "request timed out"
            other_failures += 1
            if other_failures <= PAGE_FETCH_RETRIES:
                await asyncio.sleep(1.0 * other_failures)
                continue
            break
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            last_error = f"HTTP {status_code}"
            # Permanent 404/410 should fail immediately without wasting retries
            if status_code in (404, 410):
                break
            # Try Playwright fallback once when static HTTP is blocked (403)
            if status_code == 403:
                try:
                    if rate_limiter is not None:
                        host_sem = await rate_limiter.acquire(cleaned_url)
                    try:
                        if browser_semaphore is not None:
                            async with browser_semaphore:
                                pw_url, pw_html = await _fetch_html_playwright(
                                    cleaned_url,
                                    browser_pool=browser_pool,
                                    expected_name=expected_name,
                                )
                        else:
                            pw_url, pw_html = await _fetch_html_playwright(
                                cleaned_url,
                                browser_pool=browser_pool,
                                expected_name=expected_name,
                            )
                    finally:
                        if host_sem is not None:
                            host_sem.release()
                            host_sem = None
                    pw_redirected = _is_slug_redirect(cleaned_url, pw_url)
                    pw_details = extract_page_details(
                        pw_html,
                        pw_url,
                        expected_name,
                        expected_date,
                        redirected_event=pw_redirected,
                    )
                    pw_outcome = _detail_outcome(pw_details, pw_html, expected_name, redirected_event=pw_redirected)
                    _raise_for_soft_rate_limit(pw_outcome, pw_url)
                    if pw_outcome == "ok":
                        pw_details.fetch_status = "ok"
                        if rate_limiter is not None:
                            await rate_limiter.record_success(cleaned_url)
                        return pw_details
                    if isinstance(pw_details, EventPageDetails) and pw_details.verified_event and pw_details.event_fields:
                        pw_details.fetch_status = pw_outcome
                        return pw_details
                except _RateLimitDeferred:
                    last_error = "HTTP 429"
                    break
                except httpx.HTTPStatusError as browser_exc:
                    if browser_exc.response.status_code == 429:
                        exc = browser_exc
                        status_code = 429
                        last_error = "HTTP 429"
                except Exception:
                    pass
                if status_code != 429:
                    break
            if status_code == 429:
                wait_s = await rate_limit_backoff(exc, rate_limit_failures)
                rate_limit_failures += 1
                if rate_limit_failures <= max_rate_limit_retries and wait_s <= _MAX_INLINE_RETRY_DELAY:
                    await asyncio.sleep(wait_s)
                    continue
            elif status_code >= 500:
                other_failures += 1
                if other_failures <= PAGE_FETCH_RETRIES:
                    wait_s = _retry_after_seconds(exc, other_failures - 1)
                    if wait_s > _MAX_INLINE_RETRY_DELAY:
                        break
                    if rate_limiter is not None:
                        await rate_limiter.backoff(cleaned_url, wait_s, is_rate_limit=False)
                    await asyncio.sleep(wait_s)
                    continue
            break
        except Exception as exc:
            last_error = str(exc) or "request failed"
            other_failures += 1
            if other_failures <= PAGE_FETCH_RETRIES:
                await asyncio.sleep(0.5 * other_failures)
                continue
            break

    return PageDetails(
        url=cleaned_url,
        title="",
        fetch_status=f"Could not fetch: {last_error}",
        sections=[],
    )


async def fetch_many_page_details(
    items: list[tuple[int, str]],
    on_item_done: Callable[[int, int, int, PageDetails], Awaitable[None]] | None = None,
    recover_missing: Callable[[int, PageDetails, Callable[..., Awaitable[PageDetails]]], Awaitable[PageDetails]] | None = None,
    event_names: dict[int, str] | None = None,
    event_dates: dict[int, Any] | None = None,
    rate_limit_deadlines: dict[str, float] | None = None,
) -> dict[int, PageDetails]:
    """
    Concurrently fetches page details for `(event_id, url)` pairs using a shared
    HTTPX AsyncClient pool, per-host rate limiter, and shared Playwright pool for JS fallback.
    """
    total = len(items)
    if total == 0:
        return {}

    host_counts: dict[str, int] = {}
    for _, raw_url in items:
        cleaned_item_url = (raw_url or "").strip()
        if cleaned_item_url:
            host_key = _HostRateLimiter._host_key(cleaned_item_url)
            host_counts[host_key] = host_counts.get(host_key, 0) + 1

    results: dict[int, PageDetails] = {}
    http_semaphore = asyncio.Semaphore(PAGE_FETCH_MAX_CONCURRENCY)
    browser_semaphore = asyncio.Semaphore(BROWSER_FALLBACK_MAX_CONCURRENCY)
    rate_limiter = _HostRateLimiter(
        per_host_concurrency=min(2, PAGE_FETCH_MAX_CONCURRENCY),
        min_interval_seconds=PAGE_FETCH_DELAY_SECONDS,
        host_counts=host_counts,
        rate_limit_deadlines=rate_limit_deadlines,
    )
    progress_lock = asyncio.Lock()
    completed = 0

    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*"}
    limits = httpx.Limits(
        max_connections=PAGE_FETCH_MAX_CONCURRENCY * 2,
        max_keepalive_connections=PAGE_FETCH_MAX_CONCURRENCY,
    )
    browser_pool = _SharedBrowserPool()

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(PAGE_FETCH_TIMEOUT_SECONDS),
            follow_redirects=False,
            headers=headers,
            limits=limits,
        ) as http_client:

            async def worker(event_id: int, url: str) -> None:
                nonlocal completed

                async def fetch_detail(detail_url: str, *, expected_name: str | None = None, expected_date: Any = None) -> PageDetails:
                    return await fetch_page_details(
                        detail_url, http_client=http_client, browser_pool=browser_pool,
                        browser_semaphore=browser_semaphore, rate_limiter=rate_limiter,
                        expected_name=(event_names or {}).get(event_id, "") if expected_name is None else expected_name,
                        expected_date=(event_dates or {}).get(event_id) if expected_date is None else expected_date,
                        http_semaphore=http_semaphore,
                    )

                cleaned = (url or "").strip()
                try:
                    details = await fetch_detail(cleaned)
                    if recover_missing:
                        details = await recover_missing(event_id, details, fetch_detail)
                except Exception as exc:
                    details = PageDetails(url=cleaned, fetch_status=f"Could not fetch: {exc}")

                results[event_id] = details
                async with progress_lock:
                    completed += 1
                    if on_item_done is not None:
                        await on_item_done(completed, total, event_id, details)

            await asyncio.gather(*(worker(eid, url) for eid, url in items))
    finally:
        await browser_pool.close()

    return results
