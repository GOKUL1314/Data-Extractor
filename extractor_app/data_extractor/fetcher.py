"""SSRF-safe hybrid listing page fetcher using httpx fast-path and shared Playwright Chromium."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import re
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qsl, urldefrag, urljoin, urlsplit

import httpx

from app.config import LISTING_TIMEOUT_SECONDS, MAX_LISTING_PAGES, MAX_SCROLLS, USER_AGENT
from app.data_extractor.extractor import listing_api_matches
from app.data_extractor.pagination import ApiRequest, collection_rows, next_api_request, page_signature
from app.utils.html import make_soup
from app.utils.logger import logger
from app.utils.url_safety import UnsafeURLError, validate_url

_IGNORED_API_URL_SUBSTRINGS = (
    "insights/events",
    "challenge-platform",
    "analytics",
    "telemetry",
    "sentry",
    "segment",
    "gtag",
    "doubleclick",
    "facebook.com",
    "mixpanel",
    "amplitude",
    "posthog",
)

_MORE_CONTENT_LABEL = r"^(show|load|view|see)\s+(\d+\s+)?(more|all)(\s+[a-z0-9_-]+){0,3}(\s*\(\d+\))?\s*\.{0,3}$"


def next_listing_page(html: str, url: str) -> str | None:
    """Find an explicit next-page link on the current listing's origin."""
    soup = make_soup(html)
    origin = urlsplit(url)
    for link in soup.select(
        'link[rel~="next"][href], a[rel~="next"][href], a[aria-label][href], '
        'nav a[href], [class*="pagination" i] a[href]'
    ):
        raw_href = (link.get("href") or "").strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        rels = {str(r).lower() for r in (link.get("rel") or [])}
        label = " ".join((link.get("aria-label") or link.get_text(" ", strip=True)).split()).lower()
        has_aria_label = bool((link.get("aria-label") or "").strip())
        in_pagination = bool(
            link.find_parent("nav")
            or link.find_parent(class_=re.compile(r"pagination", re.I))
            or link.find_parent(attrs={"aria-label": re.compile(r"pagination", re.I)})
        )
        if (
            "next" not in rels
            and label not in ("next page", "go to next page")
            and not ((in_pagination or has_aria_label) and label in ("next", "next ›", "next >", "next »"))
        ):
            continue
        try:
            candidate = urldefrag(urljoin(url, raw_href)).url
            parsed = urlsplit(candidate)
        except ValueError:
            continue
        if (parsed.scheme, parsed.netloc) == (origin.scheme, origin.netloc):
            return candidate
    return None


def listing_needs_rendering(url: str, html: str) -> bool:
    """Check for evidence that an HTTP response contains only part of the listing."""
    if _needs_playwright(url, html):
        return True
    soup = make_soup(html)
    if soup.select_one(
        '[data-has-more="true"], [data-next-cursor]:not([data-next-cursor=""]), '
        '[data-infinite-scroll], [data-load-more], [data-next-page]'
    ):
        return True
    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script and next_script.string:
        try:
            next_json = json.loads(next_script.string)
            has_more, has_cursor = _extract_pagination_info(next_json)
            if has_more or has_cursor:
                return True
        except Exception:
            pass
    for control in soup.select('button, [role="button"], a[href="#"], a[data-next-page]'):
        label = " ".join((control.get_text(" ", strip=True) or control.get("aria-label", "")).split())
        if re.fullmatch(_MORE_CONTENT_LABEL, label, re.IGNORECASE):
            return True
        if re.fullmatch(r"(?:load|show|view|see)\s+more(?:\s+events?)?", label, re.IGNORECASE):
            return True
    return False


def _needs_playwright(url: str, html: str) -> bool:
    """Detects whether a web page requires headless browser rendering."""
    url_lower = url.lower()
    if any(k in url_lower for k in ("lu.ma", "luma.com", "eventbrite", "meetup")):
        return True

    if not html or len(html.strip()) < 500:
        return True

    lower = html.lower()
    spa_markers = (
        "enable javascript",
        "you need to enable javascript",
        'id="__next"',
        'id="root"',
        'id="app"',
        "data-reactroot",
        "timeline-section",
    )
    if any(m in lower for m in spa_markers):
        soup = make_soup(html)
        # Strip hidden nodes and inline scripts/styles so hydration JSON does not mask an empty SPA shell.
        for noise in soup.select("[hidden], script, style, noscript, template, svg"):
            noise.decompose()
        if len(soup.get_text().strip()) < 1200:
            return True

    return False


def _fetch_httpx(url: str) -> Tuple[bool, str]:
    """SSRF-safe fast-path HTTP GET request with manual redirect validation."""
    try:
        current_url = validate_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        with httpx.Client(timeout=12.0, follow_redirects=False, headers=headers) as client:
            for _ in range(6):
                resp = client.get(current_url)
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        break
                    current_url = validate_url(urljoin(current_url, location))
                    continue
                resp.raise_for_status()
                content_type = (resp.headers.get("content-type") or "").lower()
                if (
                    content_type
                    and "html" not in content_type
                    and "xml" not in content_type
                    and "json" not in content_type
                    and "text/" not in content_type
                ):
                    return False, f"Unsupported content type: {content_type.split(';')[0]}"
                html = resp.text
                if current_url != url:
                    html = _inject_captured_api_data(html, [], fetch_metadata={"final_url": current_url})
                return True, html
        return False, "Too many redirects"
    except UnsafeURLError as exc:
        return False, f"Blocked URL: {exc}"
    except Exception as exc:
        logger.debug(f"httpx fast-path could not fetch {url}: {exc}")
        return False, str(exc)


def _is_relevant_api_payload(data: Any) -> bool:
    """Returns True if a parsed JSON response contains list/paginated event or item records."""
    keys = (
        "entries", "events", "items", "results", "upcoming_events", "past_events", "pastEvents",
        "featured_items", "calendars", "featured_calendars",
    )
    if isinstance(data, list):
        return len(data) > 0 and isinstance(data[0], dict)
    if isinstance(data, dict):
        for key in keys:
            val = data.get(key)
            if isinstance(val, list) and len(val) > 0:
                return True
        nested = data.get("data")
        if isinstance(nested, dict):
            for key in keys:
                val = nested.get(key)
                if isinstance(val, list) and len(val) > 0:
                    return True
        elif isinstance(nested, list) and len(nested) > 0 and isinstance(nested[0], dict):
            return True
    return False


def _extract_pagination_info(data: Any) -> Tuple[bool | None, bool]:
    """Extracts `(has_more, has_next_cursor)` pagination signals from an API or __NEXT_DATA__ JSON payload."""
    if not isinstance(data, dict):
        return None, False
    containers: List[dict[str, Any]] = []
    queue: List[Tuple[dict[str, Any], int]] = [(data, 0)]
    while queue:
        node, depth = queue.pop(0)
        containers.append(node)
        if depth >= 5:
            continue
        for key in ("data", "props", "pageProps", "initialData", "pagination", "pageInfo", "paging", "meta"):
            child = node.get(key)
            if isinstance(child, dict):
                queue.append((child, depth + 1))

    for container in containers:
        has_cursor = bool(container.get("next_cursor") or container.get("nextCursor") or container.get("endCursor"))
        has_more = container.get("has_more", container.get("hasMore", container.get("hasNextPage")))
        if isinstance(has_more, bool):
            return has_more, has_cursor or bool(container.get("cursor"))
        if has_cursor:
            return True, True
        page_num = container.get("page", container.get("currentPage", container.get("current_page")))
        total_pages = container.get("totalPages", container.get("total_pages"))
        if isinstance(page_num, int) and isinstance(total_pages, int) and total_pages > 0:
            has_next = page_num < total_pages
            return has_next, has_next
    return None, False


def _inject_captured_api_data(
    rendered_html: str,
    payloads: List[Dict[str, Any]],
    fetch_metadata: Dict[str, Any] | None = None,
) -> str:
    """Embeds captured XHR/fetch JSON payloads and fetch audit metadata into rendered HTML."""
    scripts: List[str] = []
    if payloads:
        serialized = json.dumps(payloads, ensure_ascii=False).replace("</", "<\\/")
        scripts.append(f'<script type="application/json" id="__CAPTURED_API_DATA__">{serialized}</script>')
    if fetch_metadata:
        meta_serialized = json.dumps(fetch_metadata, ensure_ascii=False).replace("</", "<\\/")
        scripts.append(f'<script type="application/json" id="__FETCH_METADATA__">{meta_serialized}</script>')
    if not scripts:
        return rendered_html

    script_block = "".join(scripts)
    if "</body>" in rendered_html:
        return rendered_html.replace("</body>", f"{script_block}</body>", 1)
    return rendered_html + script_block


@dataclass
class _ApiPage:
    request: ApiRequest
    data: Any
    headers: dict[str, str]
    replayable: bool = True


def _capture_api_page(response: Any, data: Any) -> _ApiPage:
    browser_request = response.request
    method = browser_request.method
    body = None
    replayable = method == "GET"
    if method == "POST":
        try:
            posted = browser_request.post_data_json
            body = posted if isinstance(posted, dict) else None
        except Exception:
            pass
        query = str((body or {}).get("query") or "").lstrip()
        # Only replay POSTs whose GraphQL document declares a read-only query.
        replayable = bool(re.match(r"^query\b", query) and not re.search(r"\b(?:mutation|subscription)\b", query))
    headers = {
        key: value for key, value in browser_request.all_headers().items()
        if not key.startswith(":")
        and key.lower() not in ("host", "cookie", "content-length", "connection", "accept-encoding")
    } if replayable else {}
    return _ApiPage(ApiRequest(browser_request.url, method, headers, body), data, response.headers, replayable)


def _paginate_captured_api(
    context: Any, html: str, listing_url: str, observed: List[_ApiPage], payloads: List[Dict[str, Any]],
) -> Dict[str, Any]:
    scopes: dict[tuple[str, str], list[_ApiPage]] = {}
    for page in observed:
        scopes.setdefault(page.request.scope(), []).append(page)
    candidates = {scope: pages for scope, pages in scopes.items() if len(pages) > 1 or any(
        next_api_request(page.request, page.data, page.headers) != (None, "complete") for page in pages
    )}
    report: Dict[str, Any] = {"pages_fetched": 0, "completed": True, "stop_reasons": []}
    if not candidates:
        return report

    # Background filters can call the same API as the visible listing. Prefer the
    # collections whose initial response matches the rendered event cards.
    batches = [(scope, page.data) for scope, pages in scopes.items() for page in pages]
    scores: dict[tuple[str, str], tuple[int, int]] = {}
    for (scope, _), score in zip(batches, listing_api_matches(html, listing_url, [data for _, data in batches])):
        scores[scope] = max(scores.get(scope, (0, 0)), score)
    routes: dict[str, list[tuple[str, str]]] = {}
    for scope in scopes:
        route = scope[0].split("?", 1)[0]
        routes.setdefault(route, []).append(scope)

    for competing in routes.values():
        paged = [scope for scope in competing if scope in candidates]
        if not paged:
            continue
        anchored = [scope for scope in competing if scores[scope][0] >= 3 and scores[scope][0] * 2 >= scores[scope][1]]
        if not anchored and len(competing) > 1:
            strongest = max(scores[scope][0] for scope in competing)
            if strongest:
                anchored = [scope for scope in competing if scores[scope][0] == strongest]
            else:
                # When DOM card anchors couldn't match custom markup, prefer primary paged collections over secondary widgets.
                primary = [
                    scope for scope in paged
                    if not re.search(r"(?:recommend|suggest|similar|related|sidebar)", scope[0], re.IGNORECASE)
                ] or paged
                row_counts = {
                    scope: sum(len(collection_rows(page.data) or []) for page in candidates[scope])
                    for scope in primary
                }
                best_rows = max(row_counts.values(), default=0)
                if best_rows > 0:
                    anchored = [scope for scope, cnt in row_counts.items() if cnt == best_rows]
            if len(anchored) != 1:
                report["stop_reasons"].append("ambiguous_api_collection")
                continue
        for scope in paged:
            if anchored and scope not in anchored:
                continue
            pages = candidates[scope]
            seen_requests = {page.request.identity() for page in pages}
            seen_pages = {page_signature(page.data) for page in pages if collection_rows(page.data)}
            report["pages_fetched"] += len(seen_pages)
            # Page numbers and offsets can arrive out of order. Use the last
            # observed response for cursor-based sequences.
            latest = max(enumerate(pages), key=lambda item: (item[1].request.position(), item[0]))[1]
            request = replace(latest.request, zero_based=any(page.request.uses_zero_based_pages() for page in pages))
            continuation, reason = next_api_request(request, latest.data, latest.headers)
            while continuation is not None:
                if not latest.replayable:
                    reason = "unsupported_api_request"
                    break
                if continuation.identity() in seen_requests:
                    reason = "repeated_request"
                    break
                if len(seen_pages) >= MAX_LISTING_PAGES:
                    reason = "page_limit"
                    break
                seen_requests.add(continuation.identity())
                try:
                    validate_url(continuation.url)
                    response = context.request.fetch(
                        continuation.url, method=continuation.method, headers=continuation.headers,
                        data=continuation.body, timeout=LISTING_TIMEOUT_SECONDS * 1000, max_redirects=0,
                    )
                    try:
                        if not response.ok:
                            reason = f"http_{response.status}"
                            break
                        data = response.json()
                        headers = response.headers
                    finally:
                        response.dispose()
                except Exception:
                    reason = "api_request_failed"
                    break
                rows = collection_rows(data)
                if rows is None:
                    reason = "unexpected_api_response"
                    break
                if not rows:
                    reason = "complete"
                    break
                signature = page_signature(data)
                if signature in seen_pages:
                    reason = "repeated_response"
                    break
                seen_pages.add(signature)
                report["pages_fetched"] += 1
                payloads.append({"url": continuation.url, "scope": scope[0], "data": data})
                continuation, reason = next_api_request(continuation, data, headers)
            if reason != "complete":
                report["stop_reasons"].append(reason)

    report["stop_reasons"] = list(dict.fromkeys(report["stop_reasons"]))
    report["completed"] = not report["stop_reasons"]
    return report


def _click_load_more_if_present(page: Any) -> bool:
    """Clicks a visible 'Load More' / 'Show More' / 'See All' pagination button if present."""
    try:
        clicked = page.evaluate("""labelPattern => {
            const pattern = new RegExp(labelPattern, 'i');
            const buttons = Array.from(document.querySelectorAll('button, [role="button"]'));
            for (const btn of buttons) {
                const txt = (btn.innerText || btn.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ');
                if (!txt || txt.length > 50) continue;
                if (!pattern.test(txt)) continue;
                const rect = btn.getBoundingClientRect();
                if (rect.width > 0 && rect.height > 0 && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
                    btn.scrollIntoView({ behavior: 'instant', block: 'center' });
                    btn.click();
                    return true;
                }
            }
            return false;
        }""", _MORE_CONTENT_LABEL)
        return bool(clicked)
    except Exception:
        return False


def _inspect_filter_tabs(page: Any) -> Dict[str, Any]:
    """Detects date/status filter tabs (e.g. Upcoming / Past) and which tab is active."""
    try:
        info = page.evaluate("""() => {
            const tabKeywords = new Set(['upcoming', 'past', 'all events', 'future', 'archive']);
            const candidates = Array.from(
                document.querySelectorAll('[role="tab"], [role="tablist"] button, [role="tablist"] a, button, a')
            );
            const tabs = [];
            let activeTab = null;
            for (const el of candidates) {
                const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                if (!txt || txt.length > 24) continue;
                if (!tabKeywords.has(txt.toLowerCase())) continue;
                const rect = el.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0) continue;
                const isSelected = el.getAttribute('aria-selected') === 'true'
                    || el.getAttribute('data-state') === 'active'
                    || /\\bactive\\b|\\bselected\\b/i.test(el.className || '');
                if (!tabs.includes(txt)) tabs.push(txt);
                if (isSelected && !activeTab) activeTab = txt;
            }
            return { available_tabs: tabs, active_tab: activeTab };
        }""")
        return info if isinstance(info, dict) else {"available_tabs": [], "active_tab": None}
    except Exception:
        return {"available_tabs": [], "active_tab": None}


def _click_tab_by_label(page: Any, label: str) -> bool:
    """Clicks a visible filter tab matching `label` (case-insensitive)."""
    try:
        clicked = page.evaluate("""(targetLabel) => {
            const needle = (targetLabel || '').trim().toLowerCase();
            const candidates = Array.from(
                document.querySelectorAll('[role="tab"], [role="tablist"] button, [role="tablist"] a, button, a')
            );
            for (const el of candidates) {
                const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                if (txt.toLowerCase() !== needle) continue;
                const rect = el.getBoundingClientRect();
                if (rect.width > 0 && rect.height > 0 && !el.disabled) {
                    el.scrollIntoView({ behavior: 'instant', block: 'center' });
                    el.click();
                    return true;
                }
            }
            return false;
        }""", label)
        return bool(clicked)
    except Exception:
        return False


def _render_with_browser(
    browser: Any,
    url: str,
    include_past_tabs: bool = False,
    paginate_api: bool = False,
) -> Tuple[bool, str]:
    """Renders a single URL inside an existing Playwright browser with scroll/API capture."""
    try:
        safe_url = validate_url(url)
    except UnsafeURLError as exc:
        return False, f"Blocked URL: {exc}"

    context = browser.new_context(
        user_agent=USER_AGENT,
        locale="en-GB",
        timezone_id="Asia/Calcutta",
        viewport={"width": 1280, "height": 800},
    )
    try:
        page = context.new_page()
        page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")

        def _route_handler(route: Any) -> None:
            req_url = route.request.url
            if req_url.startswith(("http://", "https://")):
                try:
                    validate_url(req_url, resolve_dns=False)
                except UnsafeURLError:
                    route.abort()
                    return
            route.continue_()

        page.route("**/*", _route_handler)

        captured_api_payloads: List[Dict[str, Any]] = []
        observed_api_pages: List[_ApiPage] = []
        seen_api_signatures: set[str] = set()
        api_counter = {"count": 0}
        pagination_state: Dict[str, Any] = {"has_more": None, "has_next_cursor": False, "by_scope": {}}

        def handle_response(response: Any) -> None:
            try:
                resp_url = response.url
                resp_lower = resp_url.lower()
                if any(skip in resp_lower for skip in _IGNORED_API_URL_SUBSTRINGS):
                    return
                content_type = response.headers.get("content-type", "").lower()
                if "json" not in content_type and response.request.resource_type not in ("xhr", "fetch"):
                    return
                if response.status >= 300:
                    return
                body_text = response.text()
                if not body_text or len(body_text) < 20:
                    return
                parsed = json.loads(body_text)
                if not _is_relevant_api_payload(parsed) and not (paginate_api and collection_rows(parsed) is not None):
                    return
                has_more, has_cursor = _extract_pagination_info(parsed)
                if has_more is not None:
                    scope_parsed = urlsplit(resp_url)
                    scope_params = tuple(
                        sorted(
                            (k, v)
                            for k, v in parse_qsl(scope_parsed.query, keep_blank_values=True)
                            if k.lower().replace("_", "") not in {"page", "pagenumber", "cursor", "nextcursor", "offset"}
                        )
                    )
                    scope_key = (scope_parsed.netloc.lower(), scope_parsed.path, scope_params)
                    pagination_state["by_scope"][scope_key] = has_more
                    pagination_state["has_more"] = any(pagination_state["by_scope"].values())
                    pagination_state["has_next_cursor"] = has_cursor or pagination_state["has_more"]
                sig = sha256(body_text.encode()).hexdigest()
                if sig not in seen_api_signatures:
                    seen_api_signatures.add(sig)
                    captured_api_payloads.append({"url": resp_url, "data": parsed})
                    api_counter["count"] += 1
                if paginate_api and collection_rows(parsed) is not None:
                    observed_api_pages.append(_capture_api_page(response, parsed))
            except Exception:
                pass

        page.on("response", handle_response)

        timeout_ms = LISTING_TIMEOUT_SECONDS * 1000
        navigation = None
        try:
            navigation = page.goto(safe_url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as exc:
            if "timeout" in type(exc).__name__.lower() or "timeout" in str(exc).lower():
                navigation = page.goto(safe_url, wait_until="commit", timeout=timeout_ms)
            else:
                raise
        validate_url(page.url or safe_url)
        nav_status = navigation.status if navigation else None

        # Wait briefly for initial hydration / cards rather than fixed long sleep
        try:
            page.wait_for_selector(
                ".timeline-section, [class*='event-card'], [class*='content-card'], main a[href]",
                timeout=3000,
            )
        except Exception:
            page.wait_for_timeout(1200)

        page.evaluate("""() => {
            window.__preservedSectionsByDate = new Map();
            window.__seenCardKeys = new Set();
            window.__preservedGenericCards = new Map();
            window.__snapshotTimeline = () => {
                const docEl = document.scrollingElement || document.documentElement;
                const scrollHeight = docEl ? docEl.scrollHeight : 0;
                const sections = document.querySelectorAll('.timeline-section');
                let newCount = 0;
                sections.forEach(sec => {
                    const dateTag = sec.querySelector('[class*="date-title"], [class*="timeline-title"]');
                    const dateKey = dateTag ? dateTag.innerText.trim() : '__default__';

                    if (!window.__preservedSectionsByDate.has(dateKey)) {
                        const wrapper = document.createElement('div');
                        wrapper.className = 'timeline-section preserved-section';
                        if (dateTag) {
                            wrapper.appendChild(dateTag.cloneNode(true));
                        }
                        window.__preservedSectionsByDate.set(dateKey, wrapper);
                    }
                    const targetSec = window.__preservedSectionsByDate.get(dateKey);

                    let cards = Array.from(sec.querySelectorAll('[class*="card-wrapper"], [class*="content-card"], [class*="event-card"]'));
                    if (cards.length === 0) {
                        cards = Array.from(sec.querySelectorAll('a[href]')).filter(a => {
                            const href = a.getAttribute('href') || '';
                            return a.getAttribute('aria-label') && !href.includes('k=c');
                        });
                    }

                    cards.forEach(card => {
                        const linkEl = card.tagName === 'A' ? card : card.querySelector('a[href]');
                        const href = linkEl ? (linkEl.getAttribute('href') || '') : '';
                        if (href.includes('k=c')) return;
                        const cardKey = href || card.innerText.slice(0, 80);
                        if (cardKey && !window.__seenCardKeys.has(cardKey)) {
                            window.__seenCardKeys.add(cardKey);
                            targetSec.appendChild(card.cloneNode(true));
                            newCount++;
                        }
                    });
                });
                if (sections.length === 0) {
                    const genericCards = document.querySelectorAll('[itemtype$="Event"], [class*="event-card"], [data-event-id]');
                    genericCards.forEach(card => {
                        const linkEl = card.tagName === 'A' ? card : card.querySelector('a[href]');
                        const href = linkEl ? (linkEl.getAttribute('href') || '') : '';
                        const cardKey = card.getAttribute('data-event-id') || href || (card.innerText || '').slice(0, 80);
                        if (cardKey && !window.__preservedGenericCards.has(cardKey)) {
                            window.__preservedGenericCards.set(cardKey, card.cloneNode(true));
                            newCount++;
                        }
                    });
                }
                return {
                    newCount,
                    totalCards: Math.max(window.__seenCardKeys.size, window.__preservedGenericCards.size),
                    totalLinks: document.querySelectorAll('a[href]').length,
                    scrollHeight,
                    scrollY: window.scrollY,
                    atBottom: scrollHeight <= 0 || (window.innerHeight + window.scrollY) >= (scrollHeight - 150)
                };
            };
        }""")

        scroll_stats = {"scrolls_performed": 0, "load_more_clicks": 0}

        def _scroll_until_exhausted(scroll_limit: int, phase_label: str) -> Dict[str, Any]:
            prev_state = page.evaluate("window.__snapshotTimeline()")
            prev_api_count = api_counter["count"]
            stale_rounds = 0
            click_only_rounds = 0

            for scroll_idx in range(scroll_limit):
                scroll_stats["scrolls_performed"] += 1
                clicked_more = _click_load_more_if_present(page)
                if clicked_more:
                    scroll_stats["load_more_clicks"] += 1
                    try:
                        page.wait_for_load_state("networkidle", timeout=1500)
                    except Exception:
                        pass

                page.evaluate("""() => {
                    // Keep loading sentinels in view between consecutive scrolls.
                    window.scrollBy(0, Math.max(1, Math.floor(window.innerHeight * 0.8)));
                }""")
                wait_ms = 1100 if (clicked_more or pagination_state["has_more"]) else 550
                page.wait_for_timeout(wait_ms)

                if api_counter["count"] > prev_api_count:
                    page.wait_for_timeout(500)

                state = page.evaluate("window.__snapshotTimeline()")
                cur_api_count = api_counter["count"]

                progressed = (
                    state["newCount"] > 0
                    or state["totalCards"] > prev_state["totalCards"]
                    or state["totalLinks"] > prev_state["totalLinks"]
                    or state["scrollHeight"] > prev_state["scrollHeight"]
                    or state["scrollY"] > prev_state["scrollY"]
                    or cur_api_count > prev_api_count
                )

                if progressed:
                    stale_rounds = 0
                    click_only_rounds = 0
                elif clicked_more and click_only_rounds < 2:
                    click_only_rounds += 1
                else:
                    stale_rounds += 1
                    # Nudge IntersectionObserver near bottom if API still reports more items.
                    if state["atBottom"] and pagination_state["has_more"] and stale_rounds == 1:
                        page.evaluate("""() => {
                            const docEl = document.body || document.documentElement;
                            if (!docEl) return;
                            window.scrollBy(0, -350);
                            window.scrollTo(0, docEl.scrollHeight);
                        }""")
                        page.wait_for_timeout(900)
                    bottom_limit = 4 if pagination_state["has_more"] else 2
                    if state["atBottom"] and stale_rounds >= bottom_limit:
                        logger.info(
                            "Reached page bottom (%s) after %s scrolls (cards=%s, api_responses=%s, has_more=%s).",
                            phase_label,
                            scroll_idx + 1,
                            state["totalCards"],
                            cur_api_count,
                            pagination_state["has_more"],
                        )
                        break
                    if stale_rounds >= 5:
                        logger.info(
                            "Stopped scrolling (%s) after %s stale rounds (cards=%s, api_responses=%s, has_more=%s).",
                            phase_label,
                            stale_rounds,
                            state["totalCards"],
                            cur_api_count,
                            pagination_state["has_more"],
                        )
                        break

                prev_state = state
                prev_api_count = cur_api_count

            return page.evaluate("window.__snapshotTimeline()")

        effective_max_scrolls = max(MAX_SCROLLS, 30)
        final_state = _scroll_until_exhausted(effective_max_scrolls, "default_view")

        tab_info = _inspect_filter_tabs(page)
        available_tabs = tab_info.get("available_tabs") or []
        active_tab = tab_info.get("active_tab")
        checked_past_tab = False

        if include_past_tabs and any(t.lower() == "past" for t in available_tabs):
            if (active_tab or "").lower() != "past" and _click_tab_by_label(page, "Past"):
                checked_past_tab = True
                logger.info(f"Clicked 'Past' tab on {url} to inspect past calendar events.")
                page.wait_for_timeout(1200)
                try:
                    page.wait_for_load_state("networkidle", timeout=2000)
                except Exception:
                    pass
                page.evaluate("window.__snapshotTimeline()")
                final_state = _scroll_until_exhausted(min(effective_max_scrolls, 10), "past_tab")

        try:
            page.wait_for_load_state("networkidle", timeout=2000)
        except Exception:
            pass
        final_state = page.evaluate("window.__snapshotTimeline()")

        page.evaluate("""() => {
            const docEl = document.body || document.documentElement;
            if (docEl && window.__preservedSectionsByDate && window.__preservedSectionsByDate.size > 0 && window.__seenCardKeys.size > 0) {
                const container = document.createElement('div');
                container.id = 'preserved-timeline-sections';
                window.__preservedSectionsByDate.forEach(sec => container.appendChild(sec));
                docEl.insertBefore(container, docEl.firstChild);
            } else if (docEl && window.__preservedGenericCards && window.__preservedGenericCards.size > 0) {
                const liveCount = document.querySelectorAll('[itemtype$="Event"], [class*="event-card"], [data-event-id]').length;
                if (window.__preservedGenericCards.size > liveCount) {
                    const container = document.createElement('div');
                    container.id = 'preserved-generic-cards';
                    window.__preservedGenericCards.forEach(card => container.appendChild(card));
                    docEl.insertBefore(container, docEl.firstChild);
                }
            }
        }""")

        final_url = page.url or safe_url
        validate_url(final_url)
        if nav_status and nav_status >= 400 and not captured_api_payloads:
            return False, f"HTTP {nav_status}"
        html = page.content()
        api_pagination = None
        if paginate_api:
            try:
                api_pagination = _paginate_captured_api(context, html, final_url, observed_api_pages, captured_api_payloads)
            except Exception as exc:
                api_pagination = {"pages_fetched": 0, "completed": False, "stop_reasons": ["api_pagination_error"]}
                logger.warning("Could not finish API pagination for %s: %s", url, exc)
        fetch_metadata = {
            "url": url,
            "final_url": final_url,
            "api_payloads": len(captured_api_payloads),
            "dom_cards_preserved": final_state.get("totalCards", 0) if isinstance(final_state, dict) else 0,
            "scrolls_performed": scroll_stats["scrolls_performed"],
            "load_more_clicks": scroll_stats["load_more_clicks"],
            "pagination_has_more": pagination_state["has_more"],
            "available_tabs": available_tabs,
            "active_tab": active_tab,
            "checked_past_tab": checked_past_tab,
        }
        if api_pagination is not None:
            fetch_metadata["api_pagination"] = api_pagination
            if api_pagination["pages_fetched"] or not api_pagination["completed"]:
                fetch_metadata["pagination_has_more"] = not api_pagination["completed"]
        rendered_html = _inject_captured_api_data(
            html,
            captured_api_payloads,
            fetch_metadata=fetch_metadata,
        )
        logger.info(
            "Rendered %s chars from %s via Playwright (api_payloads=%s, cards=%s, clicks=%s, tabs=%s, active_tab=%s, has_more=%s).",
            len(rendered_html),
            url,
            len(captured_api_payloads),
            fetch_metadata["dom_cards_preserved"],
            scroll_stats["load_more_clicks"],
            available_tabs,
            active_tab,
            fetch_metadata["pagination_has_more"],
        )
        return True, rendered_html
    except UnsafeURLError as exc:
        return False, f"Blocked redirect URL: {exc}"
    except Exception as exc:
        err_msg = f"Failed to fetch {url} with Playwright: {exc}"
        logger.error(err_msg)
        return False, err_msg
    finally:
        context.close()


def _fetch_playwright(url: str, include_past_tabs: bool = False) -> Tuple[bool, str]:
    """Single-URL Playwright Chromium fetch wrapper."""
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                return _render_with_browser(browser, url, include_past_tabs=include_past_tabs)
            finally:
                browser.close()
    except Exception as exc:
        return False, f"Failed to fetch {url} with Playwright: {exc}"


def fetch_page(url: str, include_past_tabs: bool = False) -> Tuple[bool, str]:
    """Fetches a single URL using httpx fast-path with SSRF checks, falling back to Playwright."""
    try:
        safe_url = validate_url(url)
    except UnsafeURLError as exc:
        return False, f"Blocked URL: {exc}"

    if any(k in safe_url.lower() for k in ("lu.ma", "luma.com")):
        return _fetch_playwright(safe_url, include_past_tabs=include_past_tabs)

    ok, html_or_err = _fetch_httpx(safe_url)
    if ok and not _needs_playwright(safe_url, html_or_err):
        logger.info(f"Fetched {len(html_or_err)} chars from {safe_url} via httpx fast-path")
        return True, html_or_err

    if not ok and html_or_err.startswith("Blocked URL:"):
        return False, html_or_err

    return _fetch_playwright(safe_url, include_past_tabs=include_past_tabs)


def fetch_pages_batch(
    urls: List[str],
    include_past_tabs: bool = False,
    paginate_api: bool = False,
) -> Dict[str, Tuple[bool, str]]:
    """
    Fetches multiple listing URLs quickly:
    - Validates all URLs against SSRF rules first.
    - Runs static httpx fetches concurrently in a thread pool.
    - Shares ONE Playwright Chromium browser instance across any JS-heavy URLs.
    """
    playwright_queue = [url for url in urls if any(k in url.lower() for k in ("lu.ma", "luma.com"))]
    http_results = fetch_http_pages([url for url in urls if url not in playwright_queue])
    results: Dict[str, Tuple[bool, str]] = {}
    for url, (ok, content) in http_results.items():
        if (ok and not listing_needs_rendering(url, content)) or (not ok and content.startswith("Blocked URL:")):
            results[url] = (ok, content)
        else:
            playwright_queue.append(url)
    results.update(render_pages(playwright_queue, include_past_tabs=include_past_tabs, paginate_api=paginate_api))
    return results


def fetch_http_pages(urls: List[str]) -> Dict[str, Tuple[bool, str]]:
    """Fetch listing HTML over HTTP so Phase A can assess it before rendering."""
    results: Dict[str, Tuple[bool, str]] = {}
    if urls:
        workers = min(len(urls), 6)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(_fetch_httpx, u): u for u in urls}
            for fut in as_completed(future_map):
                u = future_map[fut]
                try:
                    results[u] = fut.result()
                except Exception as exc:
                    results[u] = (False, str(exc))
    return results


def render_pages(
    urls: List[str], include_past_tabs: bool = False, paginate_api: bool = False,
) -> Dict[str, Tuple[bool, str]]:
    """Render fallback pages with one Chromium instance and isolated page contexts."""
    results: Dict[str, Tuple[bool, str]] = {}
    if urls:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                try:
                    for u in urls:
                        logger.info(f"Rendering page with shared Playwright Chromium: {u}")
                        try:
                            results[u] = _render_with_browser(
                                browser, u, include_past_tabs=include_past_tabs, paginate_api=paginate_api,
                            )
                        except Exception as exc:
                            results[u] = (False, f"Failed to fetch {u} with Playwright: {exc}")
                finally:
                    browser.close()
        except Exception as exc:
            for u in urls:
                if u not in results:
                    results[u] = (False, f"Failed to fetch {u} with Playwright: {exc}")

    return results
