# core/extractor.py - Step 6: Multi-strategy rule-based data extraction engine.
# Combines the results of the applicable extraction strategies:
#   a) JSON-LD (<script type="application/ld+json">)
#   b) Embedded JSON and captured API responses
#   c) Repeated DOM Cards (with field_detectors)
#   d) Heading Sections (date/category headings above cards)
#   e) Label Rules ("Label: Value" lines and list sections)
#   f) HTML Tables (table rows and columns)

import json
import re
from datetime import datetime
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse
from bs4 import BeautifulSoup, Tag
from app.data_extractor.date_utils import WEEKDAY_MAP, format_time_24h, parse_date_label
from app.data_extractor.event_identity import event_name_key, event_url_key, is_event_name, resolve_event_detail_link, resolve_event_link
from app.data_extractor.pagination import response_scope
from app.data_extractor.field_detectors import (
    detect_comments,
    detect_date,
    detect_points,
    detect_registration_status,
    detect_time,
    extract_fields_from_dom_node,
    format_currency_amount,
)
from app.data_extractor.synonyms import ENTITY_SINGULAR_MAP, match_synonym
from app.data_extractor.schemas import ColumnSpec, ExtractionPlan, Row
from app.utils.html import make_soup
from app.utils.logger import logger


def _clean_str(val: Any) -> str:
    """Cleans a string or extracts readable text."""
    if val is None:
        return ""
    text = str(val).strip()
    return re.sub(r"\s+", " ", text)


_REGISTRATION_URL_KEYS = (
    "registration_url", "registrationUrl", "registration_link", "registrationLink", "register_url", "registerUrl",
    "ticket_url", "ticketUrl", "ticket_link", "ticketLink", "booking_url", "bookingUrl", "rsvp_url", "rsvpUrl",
)
_DETAIL_URL_KEYS = (
    "event_url", "eventUrl", "event_link", "eventLink", "detail_url", "detailUrl", "canonicalUrl", "permalink",
    "url", "link", "href", "path", "external_url", "externalUrl",
)
_EVENT_START_KEYS = (
    "start_at", "startAt", "starts_at", "startsAt", "start_date", "startDate",
    "start_time", "startTime", "start_datetime", "startDateTime", "date",
)


def _structured_event_link(item: Dict[str, Any], base_url: str) -> Tuple[str, str, int]:
    """Use published URL fields. Identifiers and slugs only help match records."""
    offers = item.get("offers")
    offers = offers if isinstance(offers, list) else [offers]
    candidates = [(key, item.get(key), 3) for key in _REGISTRATION_URL_KEYS]
    candidates += [("offers.url", offer.get("url"), 3) for offer in offers if isinstance(offer, dict)]
    for key in ("registration", "ticket", "booking", "rsvp"):
        entry = item.get(key)
        if isinstance(entry, dict):
            candidates.extend((f"{key}.{field}", entry.get(field), 3) for field in ("url", "href", "link"))
    candidates += [(key, item.get(key), 2) for key in _DETAIL_URL_KEYS]
    for key, value, priority in candidates:
        if not isinstance(value, str) or _is_internal_luma_api_id(value.strip()):
            continue
        if key == "path" and "/" not in value:
            continue
        link = resolve_event_detail_link(value, base_url)
        if link:
            return link, key, priority
    return "", "", 0


def _event_identifiers(item: Dict[str, Any]) -> set[str]:
    return {
        f"{namespace}:{str(value).strip()}"
        for namespace, keys in (
            ("event", ("event_id", "eventId", "uid")),
            ("id", ("id", "api_id", "@id")),
            ("slug", ("slug",)),
        )
        for key in keys
        if isinstance(value := item.get(key), (str, int)) and str(value).strip()
    }


_TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "fbclid",
    "gclid",
}
_INTERNAL_LUMA_ID_RE = re.compile(r"^(?:calev|evt)-[A-Za-z0-9_-]+$", re.IGNORECASE)


def _strip_query_param(url: str, key: str, value: Optional[str] = None) -> str:
    """Removes a specific query parameter (e.g. 'k=c') from a URL."""
    parsed = urlparse(url)
    if not parsed.query:
        return url
    filtered = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not (k == key and (value is None or v == value))
    ]
    return urlunparse(parsed._replace(query=urlencode(filtered)))


def _strip_tracking_params(url: str) -> str:
    """Removes common tracking query parameters (utm_*, fbclid, gclid) from a URL."""
    parsed = urlparse((url or "").strip())
    if not parsed.query:
        return (url or "").strip()
    filtered = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    return urlunparse(parsed._replace(query=urlencode(filtered)))


def _is_internal_luma_api_id(value: str) -> bool:
    """Returns True for internal Luma API IDs (`calev-...`, `evt-...`) that are not public page slugs."""
    return bool(_INTERNAL_LUMA_ID_RE.match((value or "").strip()))


def _is_calendar_anchor(tag: Tag) -> bool:
    """Returns True if an anchor tag is a Luma calendar card link (contains '?k=c' or k=c param)."""
    href = (tag.get("href") or "").strip()
    if not href:
        return False
    if "?k=c" in href or "&k=c" in href:
        return True
    parsed = urlparse(href)
    return any(k == "k" and v == "c" for k, v in parse_qsl(parsed.query))


_CALENDAR_LIST_KEYS = {"calendars", "featured_calendars", "popular_calendars", "calendar_list"}


def _is_inside_calendar_section(tag: Tag) -> bool:
    """Returns True if the element is or sits inside a dedicated calendars container."""
    for el in [tag, *tag.parents]:
        if not isinstance(el, Tag):
            continue
        cls_str = " ".join(el.get("class") or []).lower()
        if any(k in cls_str for k in ("calendars-section", "calendar-list", "calendar-item", "calendar-card")):
            return True
    return False


def _is_unlocalized_utc_iso(iso_str: Any) -> bool:
    return bool(
        isinstance(iso_str, str)
        and re.search(r"T\d{2}:\d{2}.*(?:Z|[+-]00:?00)\s*$", iso_str.strip(), re.IGNORECASE)
    )


def _format_iso_datetime(iso_str: str, tz_name: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Converts an ISO 8601 datetime string to (DD-MM-YYYY, HH:MM)."""
    if not iso_str or not isinstance(iso_str, str):
        return None, None
    try:
        from datetime import datetime
        import zoneinfo

        stripped = iso_str.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{8}", stripped):
            date = datetime.fromisoformat(stripped)
            return date.strftime("%d-%m-%Y"), None
        # Normalize Zulu indicator (case-insensitive)
        clean_iso = re.sub(r"z$", "+00:00", stripped, flags=re.IGNORECASE)
        dt = datetime.fromisoformat(clean_iso)
        if tz_name and dt.tzinfo is not None:
            try:
                dt = dt.astimezone(zoneinfo.ZoneInfo(tz_name))
            except Exception:
                pass
        date_str = dt.strftime("%d-%m-%Y")
        time_str = dt.strftime("%H:%M")
        return date_str, time_str
    except Exception:
        # Fallback regex extraction
        date_match = re.search(r"(\d{4})-(\d{2})-(\d{2})", iso_str)
        time_match = re.search(r"T(\d{2}:\d{2})", iso_str)
        d_str = f"{date_match.group(3)}-{date_match.group(2)}-{date_match.group(1)}" if date_match else None
        t_str = time_match.group(1) if time_match else None
        return d_str, t_str


def _captured_api_responses(soup: BeautifulSoup) -> List[Tuple[str, Any]]:
    captured_script = soup.find("script", id="__CAPTURED_API_DATA__")
    if not captured_script or not captured_script.string:
        return []
    try:
        raw = json.loads(captured_script.string)
        if not isinstance(raw, list):
            return []
        payloads: List[Tuple[str, Any]] = []
        for item in raw:
            if isinstance(item, dict) and "data" in item:
                payloads.append((item.get("scope") or item.get("url") or "", item["data"]))
            else:
                payloads.append(("", item))
        return payloads
    except Exception:
        return []


def _iter_captured_api_payloads(soup: BeautifulSoup) -> List[Any]:
    return [payload for _, payload in _captured_api_responses(soup)]


def _extract_luma_event_lists(payload: Any) -> List[List[Dict[str, Any]]]:
    """Finds Luma event entry arrays inside a JSON payload (__NEXT_DATA__ or API response)."""
    lists: List[List[Dict[str, Any]]] = []
    if not isinstance(payload, dict):
        return lists

    def _looks_like_event_list(val: Any) -> bool:
        return (
            isinstance(val, list)
            and len(val) > 0
            and isinstance(val[0], dict)
            and ("event" in val[0] or "start_at" in val[0] or "api_id" in val[0])
        )

    # Direct API pagination payload: {"entries": [...]} or {"events": [...]}
    collection_keys = ("entries", "events", "upcoming_events", "past_events", "pastEvents", "featured_items", "items")
    for key in collection_keys:
        val = payload.get(key)
        if key in ("entries", "events", "past_events", "pastEvents") and isinstance(val, list) and val:
            lists.append(val)
        elif _looks_like_event_list(val):
            lists.append(val)

    # Nested under data: {"data": {"entries": [...]}} or {"data": {"events": [...]}}
    data_node = payload.get("data")
    if isinstance(data_node, dict):
        for key in collection_keys:
            val = data_node.get(key)
            if key in ("entries", "events", "past_events", "pastEvents") and isinstance(val, list) and val:
                lists.append(val)
            elif _looks_like_event_list(val):
                lists.append(val)

    # __NEXT_DATA__ path: props.pageProps.initialData(.data).events/entries/featured_items
    initial_data = payload.get("props", {}).get("pageProps", {}).get("initialData", {})
    if isinstance(initial_data, dict):
        for container in (initial_data, initial_data.get("data")):
            if not isinstance(container, dict):
                continue
            for key in ("entries", "events", "upcoming_events", "past_events", "pastEvents", "featured_items"):
                val = container.get(key)
                if key in ("entries", "events", "past_events", "pastEvents") and isinstance(val, list) and val:
                    lists.append(val)
                elif _looks_like_event_list(val):
                    lists.append(val)

    return lists


def _parse_luma_event_entry(ev: Dict[str, Any], base_url: str) -> Optional[Dict[str, Any]]:
    """Converts a single Luma event entry (from SSR __NEXT_DATA__ or API) into a record dict."""
    if not isinstance(ev, dict):
        return None
    item = ev.get("event") if isinstance(ev.get("event"), dict) else ev
    cal = ev.get("calendar") if isinstance(ev.get("calendar"), dict) else {}

    name = _clean_str(item.get("name") or item.get("title") or item.get("headline"))
    sources: Dict[str, str] = {"Name": "event.name"}
    rec: Dict[str, Any] = {"Name": name, "__raw_json__": ev, "__sources__": sources}

    link, link_key, priority = _structured_event_link(item, base_url)
    if link:
        rec["Link"] = link
        rec["__link_priority__"] = priority
        sources["Link"] = f"JSON {link_key}"
    if not (name or link):
        return None
    rec["__event_identifiers__"] = _event_identifiers(item)

    # Date and Time with timezone support
    start_at = item.get("start_at") or ev.get("start_at")
    tz = item.get("timezone") or ev.get("timezone")
    if start_at:
        d_str, t_str = _format_iso_datetime(start_at, tz_name=tz)
        if d_str:
            rec["Date"] = d_str
            sources["Date"] = "event.start_at"
        if t_str:
            rec["Time"] = t_str
            sources["Time"] = "event.start_at"
        if not tz and _is_unlocalized_utc_iso(start_at):
            rec["__utc_unlocalized__"] = True

    # Calendar Name & Calendar Link
    cal_name = _clean_str(cal.get("name"))
    cal_slug = _clean_str(cal.get("slug"))
    is_personal_cal = bool(cal.get("is_personal")) or cal_name.lower() == "personal"
    if cal_name:
        rec["Calendar Name"] = cal_name
        sources["Calendar Name"] = "calendar.name"
    if cal_slug:
        rec["Calendar Link"] = f"https://luma.com/{cal_slug}"
        sources["Calendar Link"] = "https://luma.com/{calendar.slug}"

    # Host (existing plain 'host' behavior), Host Name, and Host Link
    hosts_list = ev.get("hosts") if isinstance(ev.get("hosts"), list) else []
    first_host = hosts_list[0] if hosts_list and isinstance(hosts_list[0], dict) else {}
    first_host_name = _clean_str(first_host.get("name"))

    if cal_name and not is_personal_cal:
        rec["Host"] = cal_name
        sources["Host"] = "calendar.name"
    elif first_host_name:
        rec["Host"] = first_host_name
        sources["Host"] = "hosts.0.name"
    elif cal_name:
        rec["Host"] = cal_name
        sources["Host"] = "calendar.name"

    if first_host_name:
        rec["Host Name"] = first_host_name
        sources["Host Name"] = "hosts.0.name"
    elif cal_name and not is_personal_cal:
        rec["Host Name"] = cal_name
        sources["Host Name"] = "calendar.name"

    host_site = resolve_event_link(first_host.get("url") or first_host.get("website"), base_url)
    if host_site:
        rec["Host Link"] = host_site
        sources["Host Link"] = "hosts.0.url/website"

    # Location from sublocality, city_state, city, or online fallback
    geo = item.get("geo_address_info") if isinstance(item.get("geo_address_info"), dict) else {}
    for geo_key in ("sublocality", "city_state", "city"):
        geo_val = _clean_str(geo.get(geo_key))
        if geo_val:
            rec["Location"] = geo_val
            sources["Location"] = f"event.geo_address_info.{geo_key}"
            break
    geo_city = _clean_str(geo.get("city") or geo.get("city_state"))
    if geo_city:
        rec["__geo_city__"] = geo_city
    if "Location" not in rec and item.get("location_type") == "online":
        rec["Location"] = "Online"
        sources["Location"] = "event.location_type"

    # Optional Registration_status from ticket_info / registration_availability
    reg_status, reg_src = _extract_luma_registration_status(ev)
    if reg_status and reg_src:
        rec["Registration_status"] = reg_status
        sources["Registration_status"] = reg_src

    # Keep Price only for instructions that ask for a Price column
    ticket_info = ev.get("ticket_info") if isinstance(ev.get("ticket_info"), dict) else {}
    if ticket_info:
        if ticket_info.get("is_free") is True:
            rec["Price"] = "Free"
            sources["Price"] = "ticket_info.is_free"
        elif ticket_info.get("price"):
            price_obj = ticket_info.get("price")
            if isinstance(price_obj, dict) and price_obj.get("cents") is not None:
                cents = price_obj["cents"]
                curr = str(price_obj.get("currency", "")).upper()
                amount = f"{cents / 100:.2f}".rstrip("0").rstrip(".")
                rec["Price"] = f"{curr} {amount}".strip()
                sources["Price"] = "ticket_info.price"

    return rec


def _extract_luma_registration_status(ev: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """
    Deterministically derives standardized Registration_status for a Luma event entry.
    Prioritizes explicit registration status (Waitlist, Sold Out, Registration Closed,
    Near Capacity, Price TBA) over ticket price / Free, and never assumes missing price is Free.
    """
    ra = str(ev.get("registration_availability") or "").strip().lower()
    ti = ev.get("ticket_info") if isinstance(ev.get("ticket_info"), dict) else {}

    # 1. Explicit status overrides
    if ra == "waitlist" or ev.get("waitlist_active") is True:
        return "Waitlist", "registration_availability / waitlist_active"
    if ra in ("sold-out", "sold_out") or ti.get("is_sold_out") is True:
        return "Sold Out", "registration_availability / ticket_info.is_sold_out"
    if ra in ("closed", "registration-closed", "registration_closed", "ended", "past"):
        return "Registration Closed", "registration_availability"
    if ti.get("is_near_capacity") is True or ra in ("near-capacity", "near_capacity", "almost-full", "almost_full"):
        return "Near Capacity", "ticket_info.is_near_capacity"
    if ra in ("tba", "price-tba", "price_tba") or (
        ti.get("is_free") is False and ti.get("price") is None and ti.get("max_price") is None
    ):
        return "Price TBA", "ticket_info"

    # 2. Paid ticket price with currency
    if ti.get("is_free") is not True:
        price_obj = ti.get("price") or ti.get("max_price")
        if isinstance(price_obj, dict) and price_obj.get("cents") is not None:
            try:
                cents = float(price_obj["cents"])
            except (TypeError, ValueError):
                cents = 0.0
            if cents > 0:
                curr = str(price_obj.get("currency") or "USD").upper()
                return format_currency_amount(curr, cents / 100.0), "ticket_info.price"

    # 3. Free admission
    if ti.get("is_free") is True:
        return "Free", "ticket_info.is_free"
    if isinstance(ti.get("price"), dict) and ti["price"].get("cents") == 0 and ti.get("is_free") is not False:
        return "Free", "ticket_info.price"

    # 4. Explicit open registration when no price/free info was provided
    if ra == "open":
        return "Open", "registration_availability"

    return None, None


def _extract_json_ld_registration_status(item: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Extracts standardized Registration_status from schema.org JSON-LD Event fields."""
    offers_raw = item.get("offers")
    offer_list = offers_raw if isinstance(offers_raw, list) else ([offers_raw] if isinstance(offers_raw, dict) else [])

    # 1. Explicit text statuses in offer name/description
    for off in offer_list:
        if not isinstance(off, dict):
            continue
        for key in ("name", "description"):
            text_val = _clean_str(off.get(key))
            if text_val:
                detected = detect_registration_status(text_val)
                if detected in ("Waitlist", "Sold Out", "Registration Closed", "Near Capacity", "Price TBA"):
                    return detected, f"JSON-LD offers.{key}"

    # 2. Schema.org availability flags
    avail_strings = [str(off.get("availability", "")) for off in offer_list if isinstance(off, dict)]
    if any("SoldOut" in a for a in avail_strings):
        return "Sold Out", "JSON-LD offers.availability"
    if any("LimitedAvailability" in a for a in avail_strings):
        return "Near Capacity", "JSON-LD offers.availability"

    # 3. Paid price > 0
    for off in offer_list:
        if not isinstance(off, dict) or "price" not in off:
            continue
        raw_price = off.get("price")
        curr = str(off.get("priceCurrency") or "USD").strip().upper()
        try:
            num_price = float(str(raw_price).replace(",", "").strip())
        except (TypeError, ValueError):
            num_price = None
        if num_price is not None and num_price > 0:
            return format_currency_amount(curr, num_price), "JSON-LD offers.price"
        if isinstance(raw_price, str):
            detected = detect_registration_status(raw_price)
            if detected:
                return detected, "JSON-LD offers.price"

    # 4. Free admission
    if item.get("isAccessibleForFree") is True:
        return "Free", "JSON-LD isAccessibleForFree"
    for off in offer_list:
        if not isinstance(off, dict):
            continue
        raw_price = off.get("price")
        if raw_price is not None:
            try:
                if float(str(raw_price).replace(",", "").strip()) == 0:
                    return "Free", "JSON-LD offers.price"
            except (TypeError, ValueError):
                pass

    # 5. InStock without price -> Open
    if any("InStock" in a for a in avail_strings):
        return "Open", "JSON-LD offers.availability"

    return None, None


def _extract_generic_json_registration_status(item: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Extracts Registration_status from generic event JSON objects (non-Luma APIs)."""
    for key in ("registration_status", "ticket_status", "availability", "status"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            detected = detect_registration_status(val.strip())
            if detected:
                return detected, f"JSON {key}"

    if item.get("waitlist_active") is True or item.get("is_waitlist") is True:
        return "Waitlist", "JSON waitlist"
    if item.get("is_sold_out") is True or item.get("sold_out") is True:
        return "Sold Out", "JSON is_sold_out"
    if item.get("is_near_capacity") is True or item.get("near_capacity") is True:
        return "Near Capacity", "JSON is_near_capacity"

    for key in ("price", "ticket_price", "cost", "fee"):
        val = item.get(key)
        if val is not None and str(val).strip():
            detected = detect_registration_status(str(val))
            if detected:
                return detected, f"JSON {key}"
            try:
                num = float(str(val).replace(",", "").strip())
                curr = str(item.get("currency") or item.get("priceCurrency") or "USD").upper()
                if num > 0:
                    return format_currency_amount(curr, num), f"JSON {key}"
                if num == 0:
                    return "Free", f"JSON {key}"
            except (TypeError, ValueError):
                pass

    if item.get("is_free") is True:
        return "Free", "JSON is_free"

    return None, None


def _find_luma_event_hints(soup: BeautifulSoup) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Finds sublocalities and timezone names keyed by event URL slug from __NEXT_DATA__ and API data."""
    sublocalities: Dict[str, str] = {}
    timezones: Dict[str, str] = {}
    payloads: List[Any] = _iter_captured_api_payloads(soup)
    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script and next_script.string:
        try:
            payloads.append(json.loads(next_script.string))
        except Exception:
            pass

    for payload in payloads:
        for ev_list in _extract_luma_event_lists(payload):
            for ev in ev_list:
                if not isinstance(ev, dict):
                    continue
                item = ev.get("event") if isinstance(ev.get("event"), dict) else ev
                url_slug = item.get("url", "")
                if not url_slug:
                    continue
                slug_key = str(url_slug).rstrip("/").split("/")[-1]
                geo = item.get("geo_address_info") if isinstance(item.get("geo_address_info"), dict) else {}
                sublocality = geo.get("sublocality") or geo.get("city")
                if sublocality:
                    sublocalities[slug_key] = sublocality
                tz = item.get("timezone") or ev.get("timezone")
                if isinstance(tz, str) and tz.strip():
                    timezones[slug_key] = tz.strip()
    return sublocalities, timezones


# ---------------------------------------------------------------------------
# Strategy a: JSON-LD Extraction
# ---------------------------------------------------------------------------

def _extract_json_ld(soup: BeautifulSoup, base_url: str, events_only: bool = False) -> List[Dict[str, Any]]:
    """Extracts records from application/ld+json scripts."""
    records: List[Dict[str, Any]] = []
    sublocalities, timezones = _find_luma_event_hints(soup)

    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        content = (script.string or "").strip()
        if not content:
            continue
        try:
            data = json.loads(content)
            items = data if isinstance(data, list) else [data]
            for root_item in items:
                if not isinstance(root_item, dict):
                    continue

                candidates: List[Dict[str, Any]] = []
                # Check for ItemList
                if root_item.get("@type") == "ItemList" and "itemListElement" in root_item:
                    for el in root_item["itemListElement"]:
                        if isinstance(el, dict):
                            sub = el.get("item") if isinstance(el.get("item"), dict) else el
                            candidates.append(sub)
                elif "@graph" in root_item and isinstance(root_item["@graph"], list):
                    candidates.extend([g for g in root_item["@graph"] if isinstance(g, dict)])
                else:
                    candidates.append(root_item)

                for item in candidates:
                    t_val = str(item.get("@type", ""))
                    if events_only and "Event" not in t_val:
                        continue
                    if not any(k in t_val for k in ("Event", "JobPosting", "Article", "NewsArticle", "Product", "Course")):
                        continue

                    sources: Dict[str, str] = {}
                    rec: Dict[str, Any] = {"__raw_json__": item, "__sources__": sources}
                    # Name
                    rec["Name"] = _clean_str(item.get("name") or item.get("headline") or item.get("title"))
                    if rec["Name"]:
                        sources["Name"] = "JSON-LD name"

                    # Link
                    raw_link, link_key, priority = _structured_event_link(item, base_url)
                    if not raw_link:
                        identifier_url = resolve_event_link(item.get("@id"), "")
                        if identifier_url and urlparse(identifier_url).path.rstrip("/") and not urlparse(identifier_url).fragment:
                            raw_link, link_key, priority = identifier_url, "@id", 1
                    if raw_link:
                        rec["Link"] = raw_link
                        rec["__link_priority__"] = priority
                        sources["Link"] = f"JSON-LD {link_key}"
                    rec["__event_identifiers__"] = _event_identifiers(item)

                    # Date and Time (with timezone hint if available from Luma payloads or item)
                    url_slug = raw_link.rstrip("/").split("/")[-1] if raw_link else ""
                    tz_hint = item.get("timezone") if isinstance(item.get("timezone"), str) else timezones.get(url_slug)
                    start_date = item.get("startDate")
                    if "Event" not in t_val:
                        start_date = start_date or item.get("datePublished") or item.get("datePosted")
                    if start_date:
                        d_str, t_str = _format_iso_datetime(start_date, tz_name=tz_hint)
                        if d_str:
                            rec["Date"] = d_str
                            sources["Date"] = "JSON-LD startDate"
                        if t_str:
                            rec["Time"] = t_str
                            sources["Time"] = "JSON-LD startDate"
                        if not tz_hint and _is_unlocalized_utc_iso(start_date):
                            rec["__utc_unlocalized__"] = True

                    # Host / Organizer (handle both Organization/Calendar and Person/Host entries)
                    org_raw = item.get("organizer") or item.get("hiringOrganization") or item.get("author") or item.get("publisher")
                    org_list = org_raw if isinstance(org_raw, list) else ([org_raw] if org_raw else [])
                    first_org = org_list[0] if org_list else None
                    if isinstance(first_org, dict):
                        rec["Host"] = _clean_str(first_org.get("name"))
                        if rec["Host"]:
                            sources["Host"] = "JSON-LD organizer.0.name"
                    elif isinstance(first_org, str):
                        rec["Host"] = _clean_str(first_org)
                        if rec["Host"]:
                            sources["Host"] = "JSON-LD organizer"

                    for org_idx, org_entry in enumerate(org_list):
                        if not isinstance(org_entry, dict):
                            continue
                        org_type = str(org_entry.get("@type", "")).lower()
                        org_name = _clean_str(org_entry.get("name"))
                        org_url = resolve_event_link(org_entry.get("url"), base_url)
                        if org_url and "Host Link" not in rec:
                            rec["Host Link"] = org_url
                            sources["Host Link"] = f"JSON-LD organizer.{org_idx}.url"
                        if org_type == "organization":
                            if org_name and "Calendar Name" not in rec:
                                rec["Calendar Name"] = org_name
                                sources["Calendar Name"] = f"JSON-LD organizer.{org_idx}.name"
                            if org_url and "Calendar Link" not in rec:
                                rec["Calendar Link"] = org_url
                                sources["Calendar Link"] = f"JSON-LD organizer.{org_idx}.url"
                        elif org_type == "person":
                            if org_name and "Host Name" not in rec:
                                rec["Host Name"] = org_name
                                sources["Host Name"] = f"JSON-LD organizer.{org_idx}.name"
                            if org_url and "Host Link" not in rec:
                                rec["Host Link"] = org_url
                                sources["Host Link"] = f"JSON-LD organizer.{org_idx}.url"

                    # Location (with sublocality enrichment if available)
                    loc = item.get("location")
                    url_slug = raw_link.rstrip("/").split("/")[-1] if raw_link else ""
                    if url_slug in sublocalities:
                        rec["Location"] = sublocalities[url_slug]
                        sources["Location"] = "event.geo_address_info.sublocality"
                    elif isinstance(loc, dict):
                        address = loc.get("address")
                        locality = address.get("addressLocality") if isinstance(address, dict) else address
                        rec["Location"] = _clean_str(loc.get("name") or locality)
                        if rec["Location"]:
                            sources["Location"] = "JSON-LD location"
                    elif isinstance(loc, str):
                        rec["Location"] = _clean_str(loc)
                        if rec["Location"]:
                            sources["Location"] = "JSON-LD location"

                    # Description
                    if item.get("description"):
                        rec["Description"] = _clean_str(item.get("description"))
                        sources["Description"] = "JSON-LD description"

                    # Price & Registration_status
                    reg_status, reg_src = _extract_json_ld_registration_status(item)
                    if reg_status and reg_src:
                        rec["Registration_status"] = reg_status
                        sources["Registration_status"] = reg_src

                    offers = item.get("offers")
                    if isinstance(offers, list) and offers:
                        offers = offers[0]
                    if isinstance(offers, dict) and "price" in offers:
                        price_val = str(offers["price"])
                        curr = offers.get("priceCurrency", "")
                        rec["Price"] = f"{curr} {price_val}".strip() if curr else price_val
                        sources["Price"] = "JSON-LD offers.price"

                    if rec.get("Name") or rec.get("Link"):
                        records.append(rec)
        except Exception:
            continue

    return records


# ---------------------------------------------------------------------------
# Strategy b: Embedded JSON Extraction (__NEXT_DATA__ and similar)
# ---------------------------------------------------------------------------

def _record_link_key(value: Any) -> str:
    """Returns a stable deduplication key for a raw extracted record."""
    try:
        link = event_url_key(_strip_tracking_params(_clean_str(value)))
    except ValueError:
        return ""
    if link:
        link = re.sub(r"^https?://(?:www\.)?lu\.ma/", "https://luma.com/", link)
        return f"link::{link}"
    return ""


def _record_meta_key(rec: Dict[str, Any]) -> str:
    """Returns a fallback metadata key from (Name, Date) so linkless API items merge with DOM/JSON-LD rows."""
    name = event_name_key(rec.get("Name"))
    date = parse_date_label(_clean_str(rec.get("Date"))).lower()
    if name and date:
        return f"meta::{name}|{date}"
    time = _clean_str(rec.get("Time")).lower()
    return f"meta::{name}|{date}|{time}"


def _merge_one_record(existing: Dict[str, Any], incoming: Dict[str, Any]) -> None:
    """Fills missing fields and metadata on existing record from incoming record."""
    previous_link = existing.get("Link")
    if incoming.get("Link") and incoming.get("__link_priority__", 1) > existing.get("__link_priority__", 1):
        existing["Link"] = incoming["Link"]
        existing["__link_priority__"] = incoming["__link_priority__"]
        existing.setdefault("__sources__", {})["Link"] = incoming.get("__sources__", {}).get("Link", "Event link")
    if existing.get("__utc_unlocalized__") and not incoming.get("__utc_unlocalized__"):
        if incoming.get("Date"):
            existing["Date"] = incoming["Date"]
            if incoming.get("__sources__", {}).get("Date"):
                existing.setdefault("__sources__", {})["Date"] = incoming["__sources__"]["Date"]
        if incoming.get("Time"):
            existing["Time"] = incoming["Time"]
            if incoming.get("__sources__", {}).get("Time"):
                existing.setdefault("__sources__", {})["Time"] = incoming["__sources__"]["Time"]
        existing.pop("__utc_unlocalized__", None)
    for k, v in incoming.items():
        if k == "__utc_unlocalized__":
            continue
        if k == "__event_identifiers__":
            existing[k] = existing.get(k, set()) | v
        elif k == "__sources__" and isinstance(v, dict):
            ex_src = existing.setdefault("__sources__", {})
            for sk, sv in v.items():
                if sv and sk not in ex_src:
                    ex_src[sk] = sv
        elif k == "__raw_json__" and v is not None:
            raw_list = existing.setdefault("__raw_jsons__", [])
            if "__raw_json__" in existing and existing["__raw_json__"] not in raw_list:
                raw_list.insert(0, existing["__raw_json__"])
            if v not in raw_list:
                raw_list.append(v)
            if "__raw_json__" not in existing:
                existing["__raw_json__"] = v
        elif v and not existing.get(k):
            existing[k] = v
    preferred = existing.get("Link")
    if preferred and existing.get("__observed_event_link__") in (None, preferred):
        alternate = next((link for link in (previous_link, incoming.get("Link")) if link and link != preferred), None)
        if alternate:
            existing["__observed_event_link__"] = alternate


def _merge_record_lists(
    primary: List[Dict[str, Any]],
    secondary: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Merges two lists of raw record dicts by link identity key and (Name, Date) metadata key,
    keeping primary field values when present and filling missing fields from secondary.
    """
    merged: List[Dict[str, Any]] = []
    index_by_key: Dict[str, int] = {}
    index_by_meta: Dict[str, List[int]] = {}
    index_by_identifier: Dict[Tuple[str, str], set[int]] = {}

    def _index_identifiers(rec: Dict[str, Any], index: int) -> None:
        name = event_name_key(rec.get("Name"))
        if name:
            for identifier in rec.get("__event_identifiers__", ()):
                index_by_identifier.setdefault((name, identifier.split(":", 1)[-1]), set()).add(index)

    def _add_or_merge(rec: Dict[str, Any]) -> None:
        key = _record_link_key(rec.get("Link"))
        aliases = {
            alias for field in ("__table_detail_link__", "__observed_event_link__")
            if (alias := _record_link_key(rec.get(field))) and alias != key
        }
        meta_key = _record_meta_key(rec)
        target_idx = index_by_key.get(key)
        if target_idx is None:
            alias_matches = {index_by_key[alias] for alias in aliases if alias in index_by_key}
            if len(alias_matches) == 1:
                target_idx = alias_matches.pop()
        if target_idx is None and key and rec.get("__dom_event__"):
            # A real card link can use the API's identifier while the API publishes a
            # separate registration URL. Match that witnessed path to the same title.
            name = event_name_key(rec.get("Name"))
            token = unquote(urlparse(rec["Link"]).path.rstrip("/").rsplit("/", 1)[-1])
            candidates = [idx for idx in index_by_identifier.get((name, token), ())
                          if not rec.get("Date") or not merged[idx].get("Date") or _record_meta_key(merged[idx]) == meta_key]
            if len(candidates) == 1:
                target_idx = candidates[0]
        if target_idx is None and rec.get("Name") and rec.get("Date"):
            candidates = []
            for idx in index_by_meta.get(meta_key, []):
                existing = merged[idx]
                same_id = existing.get("__event_identifiers__", set()) & rec.get("__event_identifiers__", set())
                time = _clean_str(rec.get("Time"))
                other_time = _clean_str(existing.get("Time"))
                same_details = time and time != "00:00" and time == other_time and any(
                    existing.get(field) and event_name_key(existing[field]) == event_name_key(rec.get(field))
                    for field in ("Location", "Host")
                )
                linkless_match = (not key or not existing.get("Link")) and (
                    not time or not other_time or format_time_24h(time) == format_time_24h(other_time)
                ) and (
                    not rec.get("Location") or not existing.get("Location")
                    or event_name_key(rec["Location"]) == event_name_key(existing["Location"])
                )
                if same_id or same_details or linkless_match:
                    candidates.append(idx)
            if len(candidates) == 1:
                target_idx = candidates[0]

        if target_idx is not None:
            _merge_one_record(merged[target_idx], rec)
            _index_identifiers(merged[target_idx], target_idx)
            merged_key = _record_link_key(merged[target_idx].get("Link"))
            if merged_key:
                index_by_key.setdefault(merged_key, target_idx)
            for alias in aliases:
                index_by_key.setdefault(alias, target_idx)
            if key:
                index_by_key.setdefault(key, target_idx)
            return

        new_idx = len(merged)
        copy_rec = dict(rec)
        if isinstance(rec.get("__sources__"), dict):
            copy_rec["__sources__"] = dict(rec["__sources__"])
        merged.append(copy_rec)
        if key:
            index_by_key[key] = new_idx
        for alias in aliases:
            index_by_key.setdefault(alias, new_idx)
        index_by_meta.setdefault(meta_key, []).append(new_idx)
        _index_identifiers(copy_rec, new_idx)

    for rec in primary:
        _add_or_merge(rec)
    for rec in secondary:
        _add_or_merge(rec)

    return merged


_EVENT_ACTION = re.compile(r"^(?:register\b|registration\b|rsvp\b|tickets?\b|(?:get|buy|book) tickets?\b|book now\b)", re.I)
_CLICKABLE_URLS = "a[href], [data-href], [data-url], [data-registration-url], [data-event-url]"
_CARD_HEADING = "h2, h3, h4, h5, h6, [itemprop='name']"


class _ObservedEventLink(NamedTuple):
    name: str
    url: str
    priority: int
    identifiers: tuple[str, ...]
    detail_token: str
    date: str
    time: str


def _card_url(tag: Tag, base_url: str) -> Optional[str]:
    if (tag.has_attr("disabled") or tag.has_attr("download") or tag.get("aria-disabled") == "true"
        or tag.get("type", "").lower().startswith("text/calendar") or tag.find_parent("nav")):
        return None
    label = tag.get("aria-label") or tag.get_text(" ", strip=True)
    for attr in ("data-registration-url", "href", "data-href", "data-event-url", "data-url"):
        url = resolve_event_detail_link(tag.get(attr), base_url, label, tag.get("title") or "")
        if url and event_url_key(url) != event_url_key(base_url):
            if not re.search(r"/(?:log-?in|sign-?in|sign-?up|auth)(?:/|$)", urlparse(url).path, re.I):
                return url
    return None


def _observed_event_links(soup: BeautifulSoup, base_url: str) -> List[_ObservedEventLink]:
    """Read event links from headings and registration actions within the same card."""
    observations: set[_ObservedEventLink] = set()
    for heading in soup.select(_CARD_HEADING):
        label = heading.get_text(" ", strip=True)
        if not is_event_name(label) or _is_inside_calendar_section(heading):
            continue
        name = event_name_key(label)
        title_tag = heading.select_one(_CLICKABLE_URLS) or heading.find_parent("a", href=True)
        detail = _card_url(title_tag, base_url) if title_tag else None
        card = heading
        actions = []
        for parent in list(heading.parents)[:5]:
            if parent.name in ("main", "body", "html", "[document]") or len(parent.select("h2, h3, h4, h5, h6")) > 1:
                break
            card = parent
            actions = [tag for tag in card.select(_CLICKABLE_URLS) if tag.has_attr("data-registration-url")
                       or _EVENT_ACTION.match((tag.get("aria-label") or tag.get_text(" ", strip=True)).strip())]
            if actions:
                break
        date, time = "", ""
        semantic_date = card.select_one('time[datetime], [itemprop="startDate"][content], [data-start-date]')
        if semantic_date:
            value = semantic_date.get("datetime") or semantic_date.get("content") or semantic_date.get("data-start-date")
            date, time = _format_iso_datetime(value)
        if not date:
            for tag in card.select("[title], time"):
                value = tag.get("title") or tag.get_text(" ", strip=True)
                date = detect_date(value)
                if date:
                    time = detect_time(value)
                    break
        tags = [card, heading, *actions, *card.select("[data-event-id], [data-testid]")]
        ids = tuple(sorted({str(tag[attr]) for tag in tags for attr in ("data-event-id", "data-id", "data-testid") if tag.has_attr(attr)}))
        if not detail and (card.get("data-event-url") or card.get("data-href")):
            detail = _card_url(card, base_url)
        token = unquote(urlparse(detail).path.rstrip("/").rsplit("/", 1)[-1]) if detail else ""
        if detail:
            observations.add(_ObservedEventLink(name, detail, 1, ids, token, date or "", time or ""))
        for action in actions:
            link = _card_url(action, base_url)
            if link:
                observations.add(_ObservedEventLink(name, link, 3, ids, token, date or "", time or ""))

    for tag in soup.select("a[aria-label][href], [role='link'][aria-label][data-href], [role='link'][aria-label][data-url], article a[href]"):
        label = tag.get("aria-label") or tag.get_text(" ", strip=True)
        name, link = event_name_key(label), _card_url(tag, base_url)
        if is_event_name(label) and name and link and not _EVENT_ACTION.match(label) and not _is_inside_calendar_section(tag):
            token = unquote(urlparse(link).path.rstrip("/").rsplit("/", 1)[-1])
            observations.add(_ObservedEventLink(name, link, 1, (), token, "", ""))
    return sorted(observations)


def _attach_observed_event_links(records: List[Dict[str, Any]], observations: List[_ObservedEventLink]) -> None:
    occurrences: Dict[str, set[tuple[str, str]]] = {}
    for record in records:
        name = event_name_key(record.get("Name"))
        occurrences.setdefault(name, set()).add((record.get("Date", ""), record.get("Time", "")))

    for record in records:
        name = event_name_key(record.get("Name"))
        event_ids = record.get("__event_identifiers__", set())
        identifiers = {value.split(":", 1)[1] for value in event_ids}
        stable_ids = {value.split(":", 1)[1] for value in event_ids if not value.startswith("slug:")}
        normalized_date = parse_date_label(record.get("Date") or "")
        try:
            date = datetime.strptime(normalized_date, "%d-%m-%Y").date()
        except ValueError:
            date = None
        matches: Dict[str, Tuple[int, bool, int]] = {}
        for observed in observations:
            same_name = bool(name and name == observed.name)
            strong_id = any(raw == value or (len(value) >= 6 and raw.endswith((f"-{value}", f"_{value}")))
                            for raw in observed.identifiers for value in stable_ids)
            observed_date = parse_date_label(observed.date, date) if date and observed.date else ""
            same_date = bool(observed_date and observed_date == normalized_date)
            if date and observed_date and not same_date and not strong_id:
                continue
            same_token = bool(observed.detail_token and observed.detail_token in identifiers)
            if strong_id or (same_token and (same_name or same_date)):
                confidence = 3
            elif same_name and same_date:
                clock = format_time_24h(observed.time) if observed.time else ""
                record_time = format_time_24h(record.get("Time", ""))
                if clock and record_time and clock != record_time:
                    continue
                if not clock and sum(1 for day, _ in occurrences[name] if parse_date_label(day) == normalized_date) > 1:
                    continue
                confidence = 2
            elif same_name and len(occurrences[name]) == 1:
                confidence = 1
            else:
                continue
            rank = (confidence, same_date, observed.priority)
            matches[observed.url] = max(matches.get(observed.url, rank), rank)
        if not matches:
            continue
        best_rank = max(matches.values())
        best = [url for url, rank in matches.items() if rank == best_rank]
        if len(best) != 1:
            continue
        observed = best[0]
        priority = best_rank[2]
        record["__rendered_link_matched__"] = True
        current = record.get("Link")
        if current and current != observed:
            record["__observed_event_link__"] = observed if record.get("__link_priority__", 1) >= priority else current
        if not current or record.get("__link_priority__", 1) < priority:
            record["Link"] = observed
            record["__link_priority__"] = priority
            record.setdefault("__sources__", {})["Link"] = "Rendered registration action" if priority == 3 else "Rendered event title anchor"


def _read_structured_event(item: Dict[str, Any], base_url: str) -> Dict[str, Any]:
    sources: Dict[str, str] = {}
    rec: Dict[str, Any] = {"__raw_json__": item, "__sources__": sources}
    name = item.get("title") or item.get("name") or item.get("headline")
    if isinstance(name, str) and name.strip():
        rec["Name"] = _clean_str(name)
        sources["Name"] = "JSON title/name"
    host = item.get("organizer") or item.get("host")
    host = host if isinstance(host, dict) else {}
    location = item.get("location") or item.get("venue")
    if isinstance(location, dict):
        address = location.get("address")
        locality = address.get("addressLocality") if isinstance(address, dict) else address
        location = location.get("name") or location.get("city") or locality
    if item.get("isRemote") is True and not _clean_str(location):
        location = "Online"
    values = {
        "Host": item.get("hostName") or item.get("host_name") or item.get("organizerName") or host.get("name"),
        "Host Link": resolve_event_link(item.get("hostUrl") or item.get("host_url") or host.get("url"), base_url),
        "Location": location,
        "Description": item.get("description"),
    }
    for field, value in values.items():
        if isinstance(value, str) and value.strip():
            rec[field] = _clean_str(value)
            sources[field] = "JSON event field"
    link, link_key, priority = _structured_event_link(item, base_url)
    if link:
        rec["Link"] = link
        rec["__link_priority__"] = priority
        sources["Link"] = f"JSON {link_key}"
    rec["__event_identifiers__"] = _event_identifiers(item)
    date_key = next((key for key in _EVENT_START_KEYS
                     if isinstance(item.get(key), str) and item[key].strip()
                     and (key not in ("startTime", "start_time") or re.match(r"\d{4}-\d{2}-\d{2}", item[key]))), None)
    if date_key:
        raw_date = item[date_key]
        tz_hint = item.get("timezone") if isinstance(item.get("timezone"), str) else None
        date, time = _format_iso_datetime(raw_date, tz_name=tz_hint)
        if date or date_key not in ("startTime", "start_time"):
            rec["Date"] = date or _clean_str(raw_date)
            sources["Date"] = f"JSON {date_key}"
        if time:
            rec["Time"] = time
            sources["Time"] = f"JSON {date_key}"
        if not tz_hint and _is_unlocalized_utc_iso(raw_date):
            rec["__utc_unlocalized__"] = True
    if "Time" not in rec:
        for key in ("time", "startTime", "start_time", "eventTime", "event_time"):
            if isinstance(item.get(key), str) and re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]m)?", item[key].strip(), re.I):
                rec["Time"] = item[key].strip()
                sources["Time"] = f"JSON {key}"
                break
    reg_status, reg_src = _extract_generic_json_registration_status(item)
    if reg_status and reg_src:
        rec["Registration_status"] = reg_status
        sources["Registration_status"] = reg_src
    return rec


def _unwrap_event_item(item: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(item.get("node"), dict):
        item = item["node"]
    if isinstance(item.get("event"), dict):
        inner = dict(item["event"])
        for key in ("organizer", "host", "hosts", "hostName", "host_name", "location", "venue",
                    "registration_status", "ticket_info", "registration_availability", "timezone"):
            if key not in inner and key in item:
                inner[key] = item[key]
        if "hosts" in item and isinstance(item["hosts"], list) and item["hosts"] and "host" not in inner:
            inner["host"] = item["hosts"][0]
        return inner
    return item


def _generic_api_records(data: Any, base_url: str) -> List[Dict[str, Any]]:
    def scan(node: Any, depth: int = 0, event_collection: bool = False) -> List[Dict[str, Any]]:
        if depth > 7:
            return []
        if isinstance(node, list) and node and isinstance(node[0], dict):
            raw_items = [item for item in node if isinstance(item, dict)]
            items = [_unwrap_event_item(item) for item in raw_items]
            first = items[0] if items and isinstance(items[0], dict) else {}
            has_title = any(k in first for k in ("name", "title", "headline", "job_title"))
            has_fields = any(k in first for k in (*_REGISTRATION_URL_KEYS, *_DETAIL_URL_KEYS, *_EVENT_START_KEYS))
            if event_collection or (has_title and has_fields):
                records = [_read_structured_event(item, base_url) for item in items if isinstance(item, dict)]
                records = [record for record in records if record.get("Name") or record.get("Link")]
                if records:
                    return records
            for item in raw_items:
                records = scan(item, depth + 1, event_collection)
                if records:
                    return records
        elif isinstance(node, dict):
            for key, value in node.items():
                lower = key.lower()
                if lower in _CALENDAR_LIST_KEYS:
                    continue
                collection = lower.replace("_", "") in ("events", "upcomingevents", "pastevents")
                records = scan(value, depth + 1, collection or (event_collection and lower in ("nodes", "edges", "items")))
                if records:
                    return records
        return []

    return scan(data)


def listing_api_matches(html: str, base_url: str, payloads: List[Any]) -> List[Tuple[int, int]]:
    """Compare captured API batches to the cards on this listing."""
    groups = []
    for data in payloads:
        rows = [rec for items in _extract_luma_event_lists(data) for item in items
                if (rec := _parse_luma_event_entry(item, base_url))]
        groups.append(rows or _generic_api_records(data, base_url))
    observations = _observed_event_links(make_soup(html), base_url)
    _attach_observed_event_links([row for group in groups for row in group], observations)
    return [_card_match_counts(group) for group in groups]


def _card_match_counts(group: List[Dict[str, Any]]) -> Tuple[int, int]:
    occurrences = {_record_meta_key(item) for item in group if item.get("Name")}
    confirmed = {_record_meta_key(item) for item in group if item.get("__rendered_link_matched__") and item.get("Name")}
    return len(confirmed), len(occurrences)


def _extract_embedded_json(
    soup: BeautifulSoup, base_url: str, observations: Optional[List[_ObservedEventLink]] = None,
    strategy_counts: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    """Extracts records from captured XHR/fetch JSON payloads and __NEXT_DATA__."""
    payloads = [("Captured API", url, data) for url, data in _captured_api_responses(soup)]

    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script and next_script.string:
        try:
            payloads.append(("Embedded JSON", "", json.loads(next_script.string)))
        except Exception:
            pass

    if not payloads:
        return []

    collections: List[Tuple[str, str, List[Dict[str, Any]]]] = []
    for source, response_url, data in payloads:
        # Only use the specialized Luma parser when items match Luma's schema shape.
        arr_records = [
            rec for items in _extract_luma_event_lists(data) for item in items
            if isinstance(item, dict)
            and ("event" in item or "api_id" in item or "calendar" in item or "geo_address_info" in item or "ticket_info" in item)
            and (rec := _parse_luma_event_entry(item, base_url))
        ]
        if not arr_records:
            arr_records = _generic_api_records(data, base_url)
        if arr_records:
            collections.append((source, response_scope(response_url), arr_records))

    observed_links = observations if observations is not None else _observed_event_links(soup, base_url)
    _attach_observed_event_links([record for _, _, group in collections for record in group], observed_links)
    anchored_scopes = set()
    for _, scope, group in collections:
        confirmed, count = _card_match_counts(group)
        if scope and confirmed >= 3 and confirmed * 2 >= count:
            anchored_scopes.add(scope)
    anchored_routes = {urlunparse(urlparse(scope)._replace(query="")) for scope in anchored_scopes}
    metadata = soup.find("script", id="__FETCH_METADATA__")
    if metadata and re.search(r'"checked_past_tab"\s*:\s*true', metadata.get_text()):
        anchored_routes.clear()
    result: List[Dict[str, Any]] = []
    for source, scope, group in collections:
        # A rendered listing can fetch other views in the background. Their linkless rows
        # have no evidence that they belong to the listing. Keep the active collection and
        # its pages, embedded page data, and independently published or observed links.
        response_route = urlunparse(urlparse(scope)._replace(query=""))
        if response_route in anchored_routes and scope not in anchored_scopes:
            group = [record for record in group if record.get("Link")]
        if strategy_counts is not None:
            strategy_counts[source] += len(group)
        result.extend(group)
    return _merge_record_lists(result, [])


# ---------------------------------------------------------------------------
# Generic Flattened JSON Path Matcher
# ---------------------------------------------------------------------------

def _flatten_json(obj: Any, prefix: str = "", max_depth: int = 6) -> Dict[str, Any]:
    """Flattens a nested JSON dict/list into dotted paths (e.g. 'calendar.name', 'hosts.0.name')."""
    flat: Dict[str, Any] = {}
    if max_depth <= 0 or obj is None:
        return flat

    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k).strip()
            if not key_str:
                continue
            next_prefix = f"{prefix}.{key_str}" if prefix else key_str
            if isinstance(v, (dict, list)):
                flat.update(_flatten_json(v, next_prefix, max_depth - 1))
            elif v is not None and str(v).strip():
                flat[next_prefix] = v
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            next_prefix = f"{prefix}.{idx}" if prefix else str(idx)
            if isinstance(v, (dict, list)):
                flat.update(_flatten_json(v, next_prefix, max_depth - 1))
            elif v is not None and str(v).strip():
                flat[next_prefix] = v
    return flat


def _tokenize_path(path: str) -> List[str]:
    """Splits a dotted/underscored JSON path into normalized lowercase tokens."""
    raw_tokens = [t for t in re.split(r"[._]+", path.lower()) if t]
    normalized: List[str] = []
    for tok in raw_tokens:
        normalized.append(ENTITY_SINGULAR_MAP.get(tok, tok))
    return normalized


def _score_json_path(path: str, val: Any, col_words: List[str], is_url_col: bool) -> Optional[float]:
    """
    Scores a flattened JSON path against requested column words.
    Prefers paths matching all column words and ending in name/url/link when requested.
    For URL/link columns, accepts only string values starting with 'http' or '/'.
    """
    if not col_words or val is None:
        return None
    val_str = str(val).strip()
    if not val_str:
        return None

    if is_url_col:
        lower_val = val_str.lower()
        if not (lower_val.startswith("http://") or lower_val.startswith("https://") or val_str.startswith("/")):
            return None

    path_tokens = _tokenize_path(path)
    if not path_tokens:
        return None

    token_set = set(path_tokens)
    matched = [w for w in col_words if w in token_set]
    if not matched:
        return None

    score = len(matched) * 20.0
    if len(matched) == len(col_words):
        score += 100.0

    last_col_word = col_words[-1]
    last_path_tok = path_tokens[-1]

    if last_path_tok == "handle" and not any(
        w in col_words for w in ("handle", "linkedin", "twitter", "instagram", "youtube", "tiktok", "social")
    ):
        return None

    if last_col_word == "name" and last_path_tok == "name":
        score += 30.0
    elif last_col_word in ("url", "link", "website"):
        if any(
            t in ("avatar", "image", "social", "cover", "icon", "hero", "thumbnail")
            for t in path_tokens
        ) and not any(
            w in col_words for w in ("avatar", "image", "cover", "social", "photo", "icon", "hero", "thumbnail")
        ):
            return None
        if last_path_tok in ("url", "link", "website", "href"):
            score += 30.0
        elif last_col_word == "website" and "website" not in token_set:
            return None
    elif last_col_word == last_path_tok:
        score += 15.0

    if last_path_tok in ("id", "api") and not any(w in col_words for w in ("id", "api")):
        score -= 15.0

    # Prefer shallower paths and index 0 in lists
    score -= len(path_tokens) * 0.5
    for tok in path_tokens:
        if tok.isdigit():
            score -= int(tok) * 1.5

    return score if score > 0 else None


def _resolve_column_from_json(
    raw_json: Any,
    col_spec: ColumnSpec,
    flat_cache: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Attempts to fill an unresolved ColumnSpec from a record's flattened JSON paths.
    Returns (value, matched_dotted_path) or (None, None).
    """
    if raw_json is None:
        return None, None
    flat = flat_cache if flat_cache is not None else _flatten_json(raw_json)
    if not flat:
        return None, None

    col_words = [
        ENTITY_SINGULAR_MAP.get(w, w)
        for w in re.findall(r"[a-z0-9]+", col_spec.name.lower())
    ]
    if not col_words:
        return None, None

    is_url_col = col_spec.data_type == "url" or col_words[-1] in ("link", "url", "href", "website")

    best_score = -1.0
    best_path: Optional[str] = None
    best_val: Optional[str] = None

    for path, val in flat.items():
        score = _score_json_path(path, val, col_words, is_url_col)
        if score is not None and score > best_score:
            best_score = score
            best_path = path
            best_val = _clean_str(val)

    if best_path and best_val:
        return best_val, best_path
    return None, None


# ---------------------------------------------------------------------------
# Strategy c & d: Repeated Cards and Heading Sections
# ---------------------------------------------------------------------------

def _extract_hacker_news_rows(soup: BeautifulSoup, base_url: str) -> List[Dict[str, Any]]:
    """Specialized detector for Hacker News (news.ycombinator.com) post structure."""
    records: List[Dict[str, Any]] = []
    athings = soup.find_all("tr", class_="athing")
    for athing in athings:
        titleline = athing.find(class_="titleline")
        if not titleline:
            continue
        link_tag = titleline.find("a", href=True)
        if not link_tag:
            continue

        title = link_tag.get_text(strip=True)
        link = urljoin(base_url, link_tag["href"])
        rec: Dict[str, Any] = {"Name": title, "Link": link}

        # Subtext row is immediate next sibling tr containing class="subtext" or class="subline"
        subtext = athing.find_next_sibling("tr")
        if subtext:
            subline = subtext.find(class_="subtext") or subtext.find(class_="subline") or subtext
            score_tag = subline.find(class_="score")
            if score_tag:
                rec["Points"] = detect_points(score_tag.get_text()) or score_tag.get_text(strip=True)

            user_tag = subline.find(class_="hnuser")
            if user_tag:
                rec["Host"] = user_tag.get_text(strip=True)

            # Comments are in the subtext link with comments/discuss
            links = subline.find_all("a", href=True)
            for lk in links:
                txt = lk.get_text(strip=True).replace("\xa0", " ")
                if "comment" in txt or "discuss" in txt:
                    rec["Comments"] = detect_comments(txt) or ("0" if "discuss" in txt else txt)

        records.append(rec)
    return records


def _extract_heading_sections(soup: BeautifulSoup, base_url: str) -> List[Dict[str, Any]]:
    """Extract event cards that share a date heading in a timeline."""
    records: List[Dict[str, Any]] = []
    preserved_container = soup.find(id="preserved-timeline-sections")
    search_root = preserved_container if preserved_container is not None else soup
    timeline_sections = search_root.find_all(class_=lambda c: c and "timeline-section" in str(c).lower())
    if timeline_sections:
        for section in timeline_sections:
            date_label = None
            date_title_tag = section.find(class_=lambda c: c and any(k in str(c).lower() for k in ("date-title", "timeline-title")))
            if date_title_tag:
                date_label = " ".join(date_title_tag.stripped_strings)

            cards = section.find_all(class_=lambda c: c and any(k in str(c).lower() for k in ("card-wrapper", "content-card", "event-card")))
            if not cards:
                cards = [
                    a for a in section.find_all("a", href=True)
                    if a.get("aria-label") and not _is_calendar_anchor(a)
                ]

            for card in cards:
                rec = extract_fields_from_dom_node(card, base_url, inherited_date=date_label)
                if rec.get("Link") and "k=c" in rec["Link"]:
                    continue
                if rec.get("Name") or rec.get("Link"):
                    records.append(rec)

    return records


def _extract_repeated_cards(soup: BeautifulSoup, base_url: str) -> List[Dict[str, Any]]:
    """Extract records from explicit event cards or repeated card groups."""
    hn_records = _extract_hacker_news_rows(soup, base_url)
    if hn_records:
        return hn_records

    records: List[Dict[str, Any]] = []
    seen_node_ids: set[int] = set()
    seen_card_links: set[str] = set()

    def _add_card_record(node: Tag, rec: Dict[str, Any]) -> None:
        link_key = _record_link_key(rec.get("Link"))
        if link_key and link_key in seen_card_links:
            return
        seen_node_ids.add(id(node))
        if link_key:
            seen_card_links.add(link_key)
        records.append(rec)

    preserved_generic = soup.find(id="preserved-generic-cards")
    card_root = preserved_generic if preserved_generic is not None else soup

    for card in card_root.select('[itemtype$="Event"], [class~="event-card"], [data-event-id]'):
        if _is_inside_calendar_section(card) or card.find_parent(["nav", "header", "footer"]):
            continue
        rec = extract_fields_from_dom_node(card, base_url)
        if rec.get("Name"):
            if card.get("data-event-id"):
                rec["__event_identifiers__"] = {f"event:{card['data-event-id']}"}
            _add_card_record(card, rec)

    # Repeated card container detection by CSS class frequency
    class_groups: Dict[str, List[Tag]] = {}
    for el in soup.find_all(["div", "article", "section", "li"]):
        classes = el.get("class")
        if not classes or _is_inside_calendar_section(el) or el.find_parent(["nav", "header", "footer"]):
            continue
        # Join classes into a normalized selector
        cls_key = f"{el.name}." + ".".join(classes)
        # Must contain at least one non-calendar link
        anchors = el.find_all("a", href=True)
        if any(not _is_calendar_anchor(a) and _card_url(a, base_url) and is_event_name(
            a.get("aria-label") or a.get_text(" ", strip=True),
        ) for a in anchors):
            class_groups.setdefault(cls_key, []).append(el)

    def _overlaps_seen(node: Tag) -> bool:
        if id(node) in seen_node_ids:
            return True
        if any(id(parent) in seen_node_ids for parent in node.parents):
            return True
        return any(id(desc) in seen_node_ids for desc in node.find_all(True))

    # Try largest repeated groups first without stopping at just the first section when distinct sections exist.
    valid_groups = sorted((group for group in class_groups.values() if len(group) >= 2), key=len, reverse=True)
    for group in valid_groups:
        for node in group:
            if _overlaps_seen(node):
                continue
            inherited_date = None
            prev = node.find_previous(["h1", "h2", "h3", "h4"])
            if prev:
                prev_text = prev.get_text(" ", strip=True)
                if detect_date(prev_text):
                    inherited_date = prev_text

            rec = extract_fields_from_dom_node(node, base_url, inherited_date=inherited_date)
            if rec.get("Link") and "k=c" in rec["Link"]:
                continue
            if rec.get("Name") and (rec.get("Date") or rec.get("Time") or (
                rec.get("Link") and re.search(r"/(?:events?|tickets?|e)/[^/]+", urlparse(rec["Link"]).path, re.I)
            )):
                _add_card_record(node, rec)

    # Single-card fallback for listings that currently have only 1 upcoming event card.
    if not records:
        main_scope = soup.find("main") or soup.find("article") or soup.body or soup
        for group in class_groups.values():
            if len(group) != 1:
                continue
            node = group[0]
            if not (node is main_scope or main_scope in node.parents):
                continue
            if len(node.find_all(["h1", "h2", "h3", "h4"])) > 2:
                continue
            rec = extract_fields_from_dom_node(node, base_url)
            if rec.get("Link") and "k=c" in rec["Link"]:
                continue
            if rec.get("Name") and rec.get("Date") and rec.get("Link") and re.search(
                r"/(?:events?|tickets?|e)/[^/]+", urlparse(rec["Link"]).path, re.I
            ):
                _add_card_record(node, rec)

    return records


# ---------------------------------------------------------------------------
# Section-Targeted Extraction (Generic Heading -> Container -> Cards & Calendars)
# ---------------------------------------------------------------------------

def _find_section_container(
    soup: BeautifulSoup,
    keywords: Sequence[str],
    card_predicate: Optional[Callable[[Tag], bool]] = None,
    max_ancestors: int = 4,
) -> Tuple[Optional[Tag], Optional[Tag]]:
    """
    Finds the heading matching any keyword and returns (heading_tag, section_container).
    Walks up to max_ancestors parents (stopping before body/html) to locate the tightest
    container holding the section's cards.
    """
    lowered_keywords = [k.lower() for k in keywords if k]
    if not lowered_keywords:
        return None, None

    heading_candidates = soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
    if not heading_candidates:
        heading_candidates = soup.find_all(
            attrs={"role": "heading"}
        ) or soup.find_all(
            class_=lambda c: c and any(k in str(c).lower() for k in ("section-title", "heading", "title"))
        )

    matched_heading: Optional[Tag] = None
    for kw in lowered_keywords:
        for h in heading_candidates:
            txt = _clean_str(h.get_text(" ", strip=True)).lower()
            if kw in txt:
                matched_heading = h
                break
        if matched_heading is not None:
            break

    if matched_heading is None:
        return None, None

    ancestors: List[Tag] = []
    curr = matched_heading.parent
    for _ in range(max_ancestors):
        if not isinstance(curr, Tag) or curr.name in ("body", "html", "[document]"):
            break
        ancestors.append(curr)
        curr = curr.parent

    if card_predicate is not None:
        for min_count in (2, 1):
            for anc in ancestors:
                matched_links = [a for a in anc.find_all("a", href=True) if card_predicate(a)]
                if len(matched_links) >= min_count:
                    return matched_heading, anc

    for min_count in (2, 1):
        for anc in ancestors:
            if len(anc.find_all("a", href=True)) >= min_count:
                return matched_heading, anc

    return matched_heading, (ancestors[0] if ancestors else matched_heading.parent)


def _extract_card_name_and_description(card: Tag) -> Tuple[str, str]:
    """Builds (Name, Description) from a card's meaningful text lines, excluding 'Follow'."""
    lines: List[str] = []
    for chunk in card.stripped_strings:
        for subline in chunk.splitlines():
            cleaned = _clean_str(subline)
            if not cleaned or cleaned == "\u200b":
                continue
            if cleaned.lower() == "follow":
                continue
            lines.append(cleaned)

    if not lines:
        return "", ""
    name = lines[0]
    description = _clean_str(" ".join(lines[1:])) if len(lines) > 1 else ""
    return name, description


def _extract_section_cards(
    soup: BeautifulSoup,
    base_url: str,
    heading_keywords: Sequence[str],
    link_predicate: Optional[Callable[[Tag], bool]] = None,
    strip_query_key: Optional[str] = None,
    strip_query_val: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Generic section-targeted extractor: locates heading by keyword, scopes to its
    section container, and extracts repeated card records inside that container.
    """
    heading_tag, container = _find_section_container(
        soup, heading_keywords, card_predicate=link_predicate
    )
    heading_text = _clean_str(heading_tag.get_text(" ", strip=True)) if heading_tag else None

    if container is not None:
        all_anchors = container.find_all("a", href=True)
        candidate_anchors = (
            [a for a in all_anchors if link_predicate(a)]
            if link_predicate is not None
            else all_anchors
        )
    else:
        all_anchors = soup.find_all("a", href=True)
        candidate_anchors = (
            [a for a in all_anchors if link_predicate(a)]
            if link_predicate is not None
            else []
        )

    section_diag: Dict[str, Any] = {
        "section_heading_found": heading_tag is not None,
        "section_heading_text": heading_text,
        "candidate_anchors_seen": len(candidate_anchors),
    }

    if container is None:
        return [], section_diag

    records: List[Dict[str, Any]] = []
    if link_predicate is not None:
        for anchor in candidate_anchors:
            name, description = _extract_card_name_and_description(anchor)
            abs_link = urljoin(base_url, anchor["href"].strip())
            if strip_query_key:
                abs_link = _strip_query_param(abs_link, strip_query_key, strip_query_val)
            rec: Dict[str, Any] = {"__sources__": {}}
            if name:
                rec["Name"] = name
                rec["Calendar Name"] = name
                rec["__sources__"]["Name"] = "calendar card heading"
                rec["__sources__"]["Calendar Name"] = "calendar card heading"
            if description:
                rec["Description"] = description
                rec["__sources__"]["Description"] = "calendar card description"
            if abs_link:
                rec["Link"] = abs_link
                rec["Calendar Link"] = abs_link
                rec["__sources__"]["Link"] = "calendar card anchor href"
                rec["__sources__"]["Calendar Link"] = "calendar card anchor href"
            if rec.get("Name") or rec.get("Link"):
                records.append(rec)
        return records, section_diag

    # Generic repeated-card mode within the scoped section container
    class_groups: Dict[str, List[Tag]] = {}
    for el in container.find_all(["div", "article", "li", "a"]):
        if el.name == "a" and not el.get("href"):
            continue
        classes = el.get("class")
        cls_key = f"{el.name}." + ".".join(classes) if classes else el.name
        if el.name == "a" or el.find("a", href=True):
            class_groups.setdefault(cls_key, []).append(el)

    valid_groups = [grp for grp in class_groups.values() if len(grp) >= 2]
    cards = max(valid_groups, key=len) if valid_groups else candidate_anchors
    for card in cards:
        if card.name == "a":
            name, description = _extract_card_name_and_description(card)
            rec = {"Link": urljoin(base_url, card["href"].strip())}
            if name:
                rec["Name"] = name
            if description:
                rec["Description"] = description
        else:
            rec = extract_fields_from_dom_node(card, base_url)
        if rec.get("Name") or rec.get("Link"):
            records.append(rec)

    return records, section_diag


def _extract_calendar_cards(
    soup: BeautifulSoup,
    base_url: str,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Extracts calendar cards from a Calendars heading section (e.g., 'Popular Calendars').
    Collects anchors whose href contains '?k=c', builds Name (excluding 'Follow'),
    Description, and absolute Link with '?k=c' stripped.
    """
    records, section_diag = _extract_section_cards(
        soup=soup,
        base_url=base_url,
        heading_keywords=("calendars", "calendar"),
        link_predicate=_is_calendar_anchor,
        strip_query_key="k",
        strip_query_val="c",
    )
    if diagnostics is not None:
        diagnostics.update(section_diag)
    return records


def _clean_calendar_link(url: str) -> str:
    cleaned = _strip_query_param(url.strip(), "k", "c")
    if len(cleaned) > 10:
        cleaned = cleaned.rstrip("/")
    return cleaned


def _extract_anchor_calendar_name(anchor: Tag) -> str:
    """Extracts a clean calendar display name from a calendar anchor or its card wrapper."""
    heading_el = anchor.find(["h1", "h2", "h3", "h4", "h5", "h6"])
    if heading_el:
        txt = _clean_str(heading_el.get_text(" ", strip=True))
        if txt and txt.lower() != "follow":
            return txt

    name, _ = _extract_card_name_and_description(anchor)
    if name:
        return name

    for attr in ("aria-label", "title"):
        val = _clean_str(anchor.get(attr))
        if val and val.lower() != "follow":
            return val

    img = anchor.find("img", alt=True)
    if img:
        alt = _clean_str(img.get("alt"))
        if alt:
            return alt

    return ""


def _extract_calendars_from_json_payloads(
    soup: BeautifulSoup,
    base_url: str,
) -> List[Dict[str, str]]:
    """Scans __CAPTURED_API_DATA__ and __NEXT_DATA__ for calendar collections (e.g. featured_calendars)."""
    payloads: List[Any] = _iter_captured_api_payloads(soup)
    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script and next_script.string:
        try:
            payloads.append(json.loads(next_script.string))
        except Exception:
            pass

    if not payloads:
        return []

    results: List[Dict[str, str]] = []

    def _scan(node: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(node, dict):
            for key, val in node.items():
                if str(key).lower() in _CALENDAR_LIST_KEYS and isinstance(val, list):
                    for item in val:
                        if not isinstance(item, dict):
                            continue
                        cal = item.get("calendar") if isinstance(item.get("calendar"), dict) else item
                        if cal.get("is_personal") is True:
                            continue
                        name = _clean_str(
                            cal.get("name") or cal.get("calender_name") or cal.get("title")
                        )
                        raw_ref = _clean_str(
                            cal.get("url")
                            or cal.get("calender_link")
                            or cal.get("link")
                            or cal.get("href")
                            or cal.get("slug")
                        )
                        if not name or not raw_ref or name.lower() == "personal":
                            continue
                        if raw_ref.startswith(("http://", "https://")):
                            abs_link = raw_ref
                        elif "/" not in raw_ref:
                            abs_link = urljoin(base_url, f"/{raw_ref}")
                        else:
                            abs_link = urljoin(base_url, raw_ref)
                        results.append(
                            {
                                "calender_name": name,
                                "calender_link": _clean_calendar_link(abs_link),
                            }
                        )
                else:
                    _scan(val, depth + 1)
        elif isinstance(node, list):
            for child in node:
                _scan(child, depth + 1)

    for payload in payloads:
        _scan(payload)

    return results


def extract_calendars_from_html(html_content: str, source_url: str) -> List[Dict[str, str]]:
    """
    Inspects a scraped page for calendars across:
      1. Dedicated Calendars DOM sections ('Popular Calendars', '.calendars-section', etc.)
      2. Luma calendar anchor links ('?k=c')
      3. Embedded/captured JSON calendar lists ('featured_calendars', 'calendars', etc.)
    Returns a deduplicated list of `{'calender_name': ..., 'calender_link': ...}` dicts.
    """
    if not html_content:
        return []

    soup = make_soup(html_content)
    candidates: List[Dict[str, str]] = []

    # 1. Existing section-targeted DOM calendar cards
    for rec in _extract_calendar_cards(soup, source_url):
        name = _clean_str(rec.get("Calendar Name") or rec.get("Name"))
        link = _clean_str(rec.get("Calendar Link") or rec.get("Link"))
        if name and link:
            candidates.append({"calender_name": name, "calender_link": _clean_calendar_link(link)})

    # 2. Standalone '?k=c' calendar anchors or anchors inside dedicated calendar containers
    for anchor in soup.find_all("a", href=True):
        if not (_is_calendar_anchor(anchor) or _is_inside_calendar_section(anchor)):
            continue
        href = (anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        name = _extract_anchor_calendar_name(anchor)
        abs_link = _clean_calendar_link(urljoin(source_url, href))
        if name and abs_link:
            candidates.append({"calender_name": name, "calender_link": abs_link})

    # 3. Dedicated heading section named "Popular Calendars" / "Calendars" on non-Luma pages
    heading_tag, container = _find_section_container(
        soup,
        keywords=("popular calendars", "featured calendars", "event calendars", "calendars"),
    )
    if heading_tag is not None and container is not None:
        heading_txt = _clean_str(heading_tag.get_text(" ", strip=True)).lower()
        is_calendar_dir_heading = bool(
            len(heading_txt) <= 50
            and re.search(r"\bcalendars\b", heading_txt)
            and not re.search(r"\b(?:sync|add|export|connect|subscribe|import|download|google|apple|outlook)\b", heading_txt)
        )
        source_url_key = event_url_key(source_url) if source_url else ""
        if is_calendar_dir_heading:
            for anchor in container.find_all("a", href=True):
                href = (anchor.get("href") or "").strip()
                if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                    continue
                if anchor.find_parent(["nav", "footer", "header"]):
                    continue
                if any(
                    any(k in " ".join(p.get("class") or []).lower() for k in ("timeline-section", "event-card"))
                    for p in anchor.parents
                    if isinstance(p, Tag)
                ):
                    continue
                if re.search(r"/(?:e|event)/", href, re.IGNORECASE):
                    continue
                abs_link = _clean_calendar_link(urljoin(source_url, href))
                parsed_cal = urlparse(abs_link)
                cal_host = (parsed_cal.hostname or "").lower()
                cal_path = parsed_cal.path.lower()
                if any(dom in cal_host for dom in ("twitter.com", "x.com", "instagram.com", "linkedin.com", "facebook.com", "youtube.com")):
                    continue
                if re.search(r"/(?:log-?in|sign-?in|sign-?up|privacy|terms|about|contact|help|faq|pricing)(?:/|$)", cal_path):
                    continue
                if source_url_key and event_url_key(abs_link) == source_url_key:
                    continue
                name = _extract_anchor_calendar_name(anchor)
                if not name or name.lower() in ("view all", "see all", "see more", "show more", "discover", "sign in", "log in", "sign up"):
                    continue
                candidates.append({"calender_name": name, "calender_link": abs_link})

    # 4. Embedded JSON / captured XHR calendar lists
    candidates.extend(_extract_calendars_from_json_payloads(soup, source_url))

    # Deduplicate preserving order (keeping first non-empty name per normalized calendar URL)
    unique: List[Dict[str, str]] = []
    seen_keys: set[str] = set()
    for item in candidates:
        name = _clean_str(item.get("calender_name"))
        link = _clean_calendar_link(item.get("calender_link") or "")
        if not name or not link:
            continue
        norm_key = re.sub(r"^https?://(?:www\.)?lu\.ma/", "https://luma.com/", link.lower())
        if norm_key in seen_keys:
            continue
        seen_keys.add(norm_key)
        unique.append({"calender_name": name, "calender_link": link})

    return unique


# ---------------------------------------------------------------------------
# Strategy e: Label Rule Extraction ("Label: Value" and List Sections)
# ---------------------------------------------------------------------------

def _extract_label_rules(soup: BeautifulSoup, base_url: str) -> List[Dict[str, Any]]:
    """Extract event details from local groups of labeled fields."""
    records: List[Dict[str, Any]] = []
    seen: set[int] = set()
    title_label = re.compile(r"^\s*(event(?: name| title)?|name|title)\s*:", re.I)
    field_pairs = re.compile(
        r"^\s*(event(?: name| title)?|name|title|date|time|when|venue|location|address|organizer|host|"
        r"registration (?:link|status)|event link|description)\s*:[ \t]*(?:\n[ \t]*)?([^\r\n]+)", re.I | re.M,
    )
    for text in soup.find_all(string=title_label):
        if text.find_parent(["nav", "header", "footer", "script", "style"]):
            continue
        for container in text.find_parents(["div", "section", "article", "li", "dl"], limit=3):
            if id(container) in seen:
                break
            pairs = field_pairs.findall(container.get_text("\n", strip=True))
            if sum(bool(title_label.match(f"{label}:")) for label, _ in pairs) > 1:
                break
            rec: Dict[str, Any] = {}
            for label, value in pairs:
                role = "Name" if title_label.match(f"{label}:") else match_synonym(label) or label.title()
                rec[role] = value.strip()
            if "Link" in rec:
                typed_url = rec["Link"]
                rec["Link"] = resolve_event_link(typed_url, base_url) if typed_url.startswith(("/", "https://", "http://")) else None
            if not rec.get("Name") or len(rec) < 2:
                continue
            link = None
            for anchor in container.select(_CLICKABLE_URLS):
                if _EVENT_ACTION.match(anchor.get("aria-label") or anchor.get_text(" ", strip=True)):
                    link = _card_url(anchor, base_url)
                    if link:
                        break
            if not (link or any(label.lower().startswith("event") for label, _ in pairs)):
                continue
            # Prefer the actual href over the label text when the page provides both.
            if link:
                rec["Link"] = link
                rec["__link_priority__"] = 3
            records.append(rec)
            seen.add(id(container))
            break
    return records


# ---------------------------------------------------------------------------
# Strategy f: HTML Table Extraction
# ---------------------------------------------------------------------------

def _table_date(value: str, heading: str, previous: Optional[datetime]) -> str:
    date = parse_date_label(value)
    if not date or re.search(r"\b\d{4}\b", value):
        return date
    heading_date = parse_date_label(detect_date(heading) or "")
    try:
        candidate = datetime.strptime(date, "%d-%m-%Y")
    except ValueError:
        return date
    if heading_date and date[:5] == heading_date[:5]:
        if re.search(r"\b\d{4}\b", heading):
            return heading_date
        weekday = WEEKDAY_MAP.get(heading.split()[0].rstrip(",").lower())
        for offset in (0, 1, -1):
            try:
                aligned = candidate.replace(year=candidate.year + offset)
            except ValueError:
                continue
            if aligned.weekday() == weekday:
                return aligned.strftime("%d-%m-%Y")
    if previous and (previous - candidate).days > 180:
        # Month/day labels in the same schedule can continue after a year boundary.
        try:
            candidate = candidate.replace(year=max(previous.year, candidate.year + 1))
        except ValueError:
            pass
    return candidate.strftime("%d-%m-%Y")


def _table_location(title: Tag) -> Optional[str]:
    """Read an address or explicit venue next to the title in the same cell."""
    node = title
    while isinstance(node.parent, Tag) and node.name not in ("td", "th"):
        for sibling in node.next_siblings:
            if not isinstance(sibling, Tag):
                continue
            value = _clean_str(sibling.get_text(" ", strip=True))
            if re.match(r"^(?:venue|location|address)\s*[:,]", value, re.I) or re.search(
                r",\s*(?:\d+\s+\w|to be announced\s*,)", value, re.I,
            ) or value.lower() in ("online", "virtual"):
                location = re.sub(r"^(?:venue|location|address)\s*[:,]\s*", "", value, flags=re.I)
                location = re.sub(r"\bto be announced\s*,\s*", "", location, flags=re.I)
                return re.sub(r"\s+,", ",", location) or None
        node = node.parent
    return None


def _extract_tables(soup: BeautifulSoup, base_url: str) -> List[Dict[str, Any]]:
    """Extract schedule rows, including tables nested inside layout cells."""
    titles_by_row: Dict[int, List[Tag]] = {}
    for anchor in soup.select("table a[href]"):
        label = _clean_str(anchor.get("aria-label") or anchor.get_text(" ", strip=True))
        if not label or _EVENT_ACTION.match(label) or _is_calendar_anchor(anchor) or not _card_url(anchor, base_url):
            continue
        for row in anchor.find_parents("tr", limit=4):
            titles_by_row.setdefault(id(row), []).append(anchor)

    records: List[Dict[str, Any]] = []
    headers: Dict[int, List[Optional[str]]] = {}
    headings: Dict[int, str] = {}
    previous_dates: Dict[int, datetime] = {}
    for row in soup.find_all("tr"):
        table = row.find_parent("table")
        if table is None or row.find_parent(["nav", "header", "footer"]) or _is_inside_calendar_section(row):
            continue
        cells = row.find_all(["td", "th"], recursive=False)
        if not cells:
            continue
        table_id = id(table)
        titles = titles_by_row.get(id(row), [])
        if not titles and all(not cell.find("table") for cell in cells):
            labels = [event_name_key(cell.get_text(" ", strip=True)) for cell in cells]
            roles = [match_synonym(label) for label in labels]
            generic_schedule = (
                "Name" in roles and "Date" in roles
                and any(role in roles for role in ("Time", "Location", "Registration_status"))
                and not any(re.search(r"\b(?:job|article|product|posted|published|hiring)\b", label) for label in labels)
            )
            if (any(cell.name == "th" for cell in cells) or not any(cell.find("a") for cell in cells)) and (
                any(label in ("event", "events", "event name", "event title") for label in labels)
                or generic_schedule
            ):
                role_map = {"events": "Name", "event title": "Name", "registration": "Link", "tickets": "Link", "rsvp": "Link", "start date": "Date"}
                headers[table_id] = [role_map.get(label, role) for label, role in zip(labels, roles)]
                continue
            if len(cells) == 1:
                label = _clean_str(cells[0].get_text(" ", strip=True))
                if label and len(label) <= 45 and detect_date(label) and not detect_time(label):
                    headings[table_id] = label
        roles = headers.get(table_id, [])
        fields = {role: cell for role, cell in zip(roles, cells) if role}
        title_cell = fields.get("Name")
        if title_cell is not None:
            title = next((anchor for anchor in titles if any(parent is title_cell for parent in anchor.parents)), None)
            name = _clean_str(title.get_text(" ", strip=True) if title else title_cell.get_text(" ", strip=True))
        elif len(titles) == 1:
            title = titles[0]
            name = _clean_str(title.get("aria-label") or title.get_text(" ", strip=True))
        else:
            continue
        if not name:
            continue
        title_url = _card_url(title, base_url) if title else None
        date_heading = headings.get(table_id, "")
        if title_cell is None:
            # In layout tables the title can be nested inside the scheduled row.
            # Inspect its other cells only, so a date or time in the title cannot qualify navigation or ads.
            assert title is not None
            title_parents = {id(parent) for parent in title.parents}
            schedule = " ".join(cell.get_text(" ", strip=True) for cell in cells if id(cell) not in title_parents)
            event_path = bool(title_url and re.search(r"/(?:events?|tickets?)/[^/]+", urlparse(title_url).path, re.I))
            if not (event_path and (detect_date(schedule) or (date_heading and detect_time(schedule)))):
                continue
        else:
            schedule = ""

        try:
            rec = extract_fields_from_dom_node(row, base_url)
        except ValueError:
            rec = {}
        rec["Name"] = name
        detail = title_url
        link_cell = fields.get("Link")
        explicit = None
        if link_cell is not None:
            explicit = next((url for a in link_cell.select(_CLICKABLE_URLS) if (url := _card_url(a, base_url))), None)
            explicit = explicit or resolve_event_link(_clean_str(link_cell.get_text(" ", strip=True)), "")
            detail = explicit or detail
        action = next((url for a in row.select(_CLICKABLE_URLS)
                       if (a.has_attr("data-registration-url") or _EVENT_ACTION.match(a.get("aria-label") or a.get_text(" ", strip=True)))
                       and (url := _card_url(a, base_url))), None)
        if action or detail:
            rec["Link"] = action or detail
            rec["__link_priority__"] = 3 if action or explicit else 1
            if title_url and title_url != rec["Link"]:
                rec["__table_detail_link__"] = title_url
        else:
            rec.pop("Link", None)

        for field in ("Date", "Time", "Location", "Host", "Host Name", "Registration_status", "Description"):
            if (cell := fields.get(field)) is not None:
                value = _clean_str(cell.get_text(" ", strip=True))
                if value:
                    rec[field] = value
        date = detect_date(schedule) or rec.get("Date") or detect_date(date_heading)
        if date:
            rec["Date"] = _table_date(date, date_heading, previous_dates.get(table_id))
            try:
                previous_dates[table_id] = datetime.strptime(rec["Date"], "%d-%m-%Y")
            except ValueError:
                pass
        if clock := detect_time(schedule):
            rec["Time"] = clock
        if not rec.get("Location") and title is not None:
            if location := _table_location(title):
                rec["Location"] = location
        records.append(rec)
    return records


# ---------------------------------------------------------------------------
# Main Orchestrator: Multi-Strategy Execution & Mapping
# ---------------------------------------------------------------------------

def _is_login_or_block_page(html: str) -> Tuple[bool, str]:
    """Detects if page content indicates a CAPTCHA, bot block, or login wall."""
    lower = html.lower()
    if any(k in lower for k in ("challenge-running", "cf-browser-verification", "turnstile", "captcha", "datadome", "perimeterx")):
        return True, "Cloudflare / Bot Challenge Page"
    if any(k in lower for k in ("access denied", "403 forbidden", "just a moment...")):
        return True, "Access Denied / 403 Forbidden"
    if "<input type=\"password\"" in lower or ("sign in" in lower and "log in" in lower and len(lower) < 2000):
        return True, "Authentication / Login Wall"
    return False, ""


def extract_rows_from_text(
    html_content: str,
    source_url: str,
    plan: ExtractionPlan,
    manual_selectors: Optional[Dict[str, str]] = None,
    page_url: Optional[str] = None,
) -> Tuple[List[Row], str, Dict[str, Any]]:
    """
    Extracts structured rows matching the plan by combining applicable strategies.
    
    Strategies tried in sequence:
      1. JSON-LD (<script type="application/ld+json">)
      2. Embedded JSON (__NEXT_DATA__)
      3. Repeated DOM Cards & Heading Sections
      4. Label Rules
      5. HTML Tables
      
    Args:
        html_content: Raw rendered HTML of the web page.
        source_url: The URL being processed.
        plan: Planned schema columns and types.
        manual_selectors: Optional dictionary mapping column names to CSS selectors.
        
    Returns:
        Tuple[List[Row], str, Dict[str, Any]]: (Extracted rows, Strategy used, Diagnostics dict).
    """
    soup = make_soup(html_content)
    listing_url = source_url
    source_url = page_url or source_url
    target_section = getattr(plan, "target_section", None)

    raw_records: List[Dict[str, Any]] = []
    strategy_used = "None"
    section_diag: Dict[str, Any] = {}
    strategy_counts: Dict[str, int] = {}
    merged_duplicates = 0
    observed_links = _observed_event_links(soup, source_url) if target_section != "calendars" else []

    if target_section == "calendars":
        strategies_tried = ["Section-Targeted Calendars (_extract_calendar_cards)"]
        raw_records = _extract_calendar_cards(soup, source_url, diagnostics=section_diag)
        if raw_records:
            strategy_used = "Section-Targeted Calendars (_extract_calendar_cards)"
    elif target_section:
        strategies_tried = [f"Section-Targeted Cards ({target_section})"]
        raw_records, section_diag = _extract_section_cards(
            soup, source_url, heading_keywords=(target_section,)
        )
        if raw_records:
            strategy_used = f"Section-Targeted Cards ({target_section})"
    else:
        strategy_counts = dict.fromkeys((
            "JSON-LD", "Embedded JSON", "Captured API", "DOM cards", "Heading sections", "Label rules", "HTML tables",
        ), 0)
        strategies_tried = list(strategy_counts)
        json_ld_records = _extract_json_ld(soup, source_url)
        strategy_counts["JSON-LD"] = len(json_ld_records)
        embedded_records = _extract_embedded_json(soup, source_url, observed_links, strategy_counts)
        for group in sorted((embedded_records, json_ld_records), key=len, reverse=True):
            raw_records.extend(group)
        # Schedule rows carry scoped field associations that can fill gaps in card heuristics.
        for name, extract in (
            ("HTML tables", _extract_tables),
            ("Heading sections", _extract_heading_sections),
            ("DOM cards", _extract_repeated_cards),
            ("Label rules", _extract_label_rules),
        ):
            try:
                records = extract(soup, source_url)
            except ValueError as exc:
                logger.warning("%s extraction could not parse %s: %s", name, source_url, exc)
                continue
            strategy_counts[name] = len(records)
            if name in ("DOM cards", "Heading sections"):
                for record in records:
                    record["__dom_event__"] = True
                    if _EVENT_ACTION.match(record.get("Location") or ""):
                        record.pop("Location", None)
            raw_records.extend(records)
        strategy_used = " + ".join(name for name, count in strategy_counts.items() if count) or strategy_used

    if target_section != "calendars":
        for record in raw_records:
            if not is_event_name(record.get("Name")):
                record.pop("Name", None)
            for field in ("Link", "__observed_event_link__", "__table_detail_link__"):
                if record.get(field) and not resolve_event_detail_link(record[field], source_url):
                    record.pop(field)
        raw_records = [record for record in raw_records if record.get("Name") or record.get("Link")]
        _attach_observed_event_links([
            record for record in raw_records if not record.get("__rendered_link_matched__")
        ], observed_links)
        candidate_count = len(raw_records)
        raw_records = _merge_record_lists(raw_records, [])
        merged_duplicates = candidate_count - len(raw_records)

    # Diagnostics if no records were found
    is_blocked, block_reason = _is_login_or_block_page(html_content)
    diagnostics: Dict[str, Any] = {
        "text_length": len(soup.get_text().strip()),
        "is_block_or_login": is_blocked,
        "block_reason": block_reason,
        "strategies_tried": strategies_tried,
        "strategy_counts": strategy_counts,
    }
    if target_section:
        diagnostics["target_section"] = target_section
        diagnostics.update(section_diag)

    if not raw_records:
        logger.warning(f"No records extracted from {source_url}. Diagnostics: {diagnostics}")
        return [], "No matching records found", diagnostics

    # Apply manual CSS selectors if specified by user
    if manual_selectors:
        for col_name, selector in manual_selectors.items():
            if not selector or not selector.strip():
                continue
            matched_nodes = soup.select(selector.strip())
            for idx, raw_rec in enumerate(raw_records):
                if idx < len(matched_nodes):
                    raw_rec[col_name] = matched_nodes[idx].get_text(strip=True)
                    raw_rec.setdefault("__sources__", {})[col_name] = f"manual CSS ({selector.strip()})"

    # Determine primary item link column for deduplication (e.g. 'Link' or 'Registration Link')
    dedup_link_col = "Link"
    for c in plan.columns:
        if c.name == "Link" or c.canonical_role == "Link":
            dedup_link_col = c.name
            break

    # Normalize extracted records against planned columns and track per-column sources
    final_rows: List[Row] = []
    seen_links: Dict[str, Row] = {}
    duplicate_count = merged_duplicates
    column_sources: Dict[str, str] = {}

    for item in raw_records:
        normalized_data: Dict[str, Any] = {}
        item_sources = item.get("__sources__") if isinstance(item.get("__sources__"), dict) else {}
        raw_jsons = item.get("__raw_jsons__") if isinstance(item.get("__raw_jsons__"), list) else []
        if not raw_jsons and item.get("__raw_json__") is not None:
            raw_jsons = [item.get("__raw_json__")]
        flat_caches: List[Dict[str, Any]] = []

        for col_spec in plan.columns:
            col_name = col_spec.name
            if col_name == "Source Website":
                normalized_data["Source Website"] = listing_url
                column_sources.setdefault("Source Website", "input URL")
                continue

            val: Any = None
            matched_source: Optional[str] = None

            # 1. Exact key match on built-in / manual record dict
            if col_name in item and item[col_name] is not None and str(item[col_name]).strip():
                val = item[col_name]
                matched_source = item_sources.get(col_name) or strategy_used

            # 2. Case-insensitive key match
            if val is None:
                for k, v in item.items():
                    if k.startswith("__"):
                        continue
                    if k.lower() == col_name.lower() and v is not None and str(v).strip():
                        val = v
                        matched_source = item_sources.get(k) or strategy_used
                        break

            # 3. Canonical role lookup (e.g. 'Event Name' -> 'Name', 'Registration Link' -> 'Link')
            if val is None:
                role = col_spec.canonical_role or match_synonym(col_name)
                if role and role in item and item[role] is not None and str(item[role]).strip():
                    val = item[role]
                    matched_source = item_sources.get(role) or strategy_used

            # 4. Generic flattened JSON path scoring across any JSON-based record
            # (Skip for Registration_status, which uses dedicated prioritized status/price rules)
            is_reg_status_col = (
                col_spec.canonical_role == "Registration_status"
                or col_name == "Registration_status"
            )
            core_role = col_spec.canonical_role or col_name
            if val is None and raw_jsons and not is_reg_status_col and col_name != dedup_link_col and core_role not in (
                "Name", "Date", "Time", "Host", "Host Name", "Host Link", "Location",
            ):
                if not flat_caches:
                    flat_caches = [_flatten_json(rj) for rj in raw_jsons]
                for rj, fc in zip(raw_jsons, flat_caches):
                    json_val, json_path = _resolve_column_from_json(rj, col_spec, flat_cache=fc)
                    if json_val is not None and json_path:
                        val = json_val
                        matched_source = json_path
                        break

            if val is not None and str(val).strip():
                normalized_data[col_name] = str(val).strip()
                if matched_source and col_name not in column_sources:
                    column_sources[col_name] = matched_source
            else:
                normalized_data[col_name] = "Not found"

        if item.get("__geo_city__"):
            normalized_data["__geo_city__"] = str(item["__geo_city__"]).strip()
        if item.get("__event_identifiers__"):
            normalized_data["__event_identifiers__"] = sorted(item["__event_identifiers__"])
        if item.get("__observed_event_link__"):
            normalized_data["__observed_event_link__"] = item["__observed_event_link__"]
        if item.get("Description"):
            normalized_data["__event_description__"] = _clean_str(item["Description"])
        normalized_data["__link_priority__"] = item.get("__link_priority__", 1)

        raw_link = normalized_data.get(dedup_link_col, "")
        resolve_link = resolve_event_link if target_section == "calendars" else resolve_event_detail_link
        link_val = resolve_link(raw_link, source_url) if raw_link != "Not found" else None
        if link_val:
            link_val = _strip_tracking_params(link_val)
            normalized_data[dedup_link_col] = link_val
            dedup_key = re.sub(r"^https?://(?:www\.)?lu\.ma/", "https://luma.com/", event_url_key(link_val))
            existing_row = seen_links.get(dedup_key)
            if existing_row is not None:
                for col_key, col_val in normalized_data.items():
                    if not col_key.startswith("__") and existing_row.data.get(col_key) in (None, "", "Not found") and col_val not in (None, "", "Not found"):
                        existing_row.data[col_key] = col_val
                duplicate_count += 1
                continue
            row_obj = Row(data=normalized_data, source_url=listing_url)
            seen_links[dedup_key] = row_obj
            final_rows.append(row_obj)
        else:
            normalized_data[dedup_link_col] = "Not found"
            final_rows.append(Row(data=normalized_data, source_url=listing_url))

    # Finalize column_sources for any column that stayed "Not found" across all rows
    for col_spec in plan.columns:
        if col_spec.name not in column_sources:
            column_sources[col_spec.name] = "Not found"
            logger.warning(f"No source found for column '{col_spec.name}' on {source_url}.")

    source_summary = ", ".join(f"{col} <- {src}" for col, src in column_sources.items())
    logger.info(f"Column sources for {source_url}: {source_summary}")
    logger.info(
        f"Extracted {len(final_rows)} rows from {source_url} using strategy: '{strategy_used}' "
        f"({duplicate_count} duplicates removed)."
    )
    if strategy_counts:
        logger.info("Strategy counts for %s: %s. Final unique records: %s.", source_url, strategy_counts, len(final_rows))
    diagnostics["duplicate_count"] = duplicate_count
    diagnostics["column_sources"] = column_sources
    return final_rows, strategy_used, diagnostics
