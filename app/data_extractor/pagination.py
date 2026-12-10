"""Read pagination from the listing API's observed request and response."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
import json
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx


def _key(name: str) -> str:
    return name.lower().replace("_", "").replace("-", "")


_PAGE = {"page", "pagenumber", "currentpage", "pageindex"}
_OFFSET = {"offset", "skip", "start"}
_LIMIT = {"limit", "pagesize", "perpage", "first"}
_CURSOR = {"cursor", "after", "endcursor", "nextcursor", "pagetoken", "nextpagetoken", "continuation", "continuationtoken", "nextcontinuationtoken"}
_POSITION = _PAGE | _OFFSET | _CURSOR
_COLLECTIONS = {"events", "upcomingevents", "pastevents", "entries", "items", "results", "nodes", "edges", "data", "featuredevents", "featureditems", "calendars", "featuredcalendars"}
_META = {"data", "meta", "pagination", "pageinfo", "paging", "links", "events", "extensions"}


def collection_rows(data: Any) -> list[Any] | None:
    if isinstance(data, list):
        return data if not data or isinstance(data[0], dict) else None
    if isinstance(data, dict):
        for key, value in data.items():
            if _key(key) in _COLLECTIONS and isinstance(value, list):
                rows = collection_rows(value)
                if rows is not None:
                    return rows
        for value in data.values():
            if isinstance(value, dict):
                rows = collection_rows(value)
                if rows is not None:
                    return rows
    return None


def page_signature(data: Any) -> str:
    rows = collection_rows(data) or []
    serialized = sorted(json.dumps(row, sort_keys=True, ensure_ascii=False) for row in rows)
    return sha256("\n".join(serialized).encode()).hexdigest()


def response_scope(url: str) -> str:
    parts = urlsplit(url)
    filters = sorted((key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                     if _key(key) not in _POSITION | _LIMIT)
    return urlunsplit(parts._replace(query=urlencode(filters), fragment=""))


@dataclass
class ApiRequest:
    url: str
    method: str = "GET"
    headers: dict[str, str] | None = None
    body: dict[str, Any] | None = None
    zero_based: bool = False
    total_pages: int | None = None
    total_records: int | None = None
    page_size: int | None = None

    def parameters(self) -> list[tuple[str, Any]]:
        query = parse_qsl(urlsplit(self.url).query, keep_blank_values=True)
        variables = (self.body or {}).get("variables")
        return [*query, *variables.items()] if isinstance(variables, dict) else query

    def with_parameter(self, key: str, value: Any) -> ApiRequest:
        variables = (self.body or {}).get("variables")
        if isinstance(variables, dict) and (key in variables or not any(name == key for name, _ in self.parameters())):
            return replace(self, body={**self.body, "variables": {**variables, key: value}})
        parts = urlsplit(self.url)
        params = parse_qsl(parts.query, keep_blank_values=True)
        updated = [(name, value if name == key else prior) for name, prior in params]
        if not any(name == key for name, _ in params):
            updated.append((key, value))
        return replace(self, url=urlunsplit(parts._replace(query=urlencode(updated))))

    def scope(self) -> tuple[str, str]:
        body = self.body or {}
        if isinstance(body.get("variables"), dict):
            body = {**body, "variables": {k: v for k, v in body["variables"].items() if _key(k) not in _POSITION | _LIMIT}}
        return response_scope(self.url), self.method + " " + json.dumps(body, sort_keys=True)

    def identity(self) -> tuple[str, str]:
        return self.url, json.dumps(self.body, sort_keys=True)

    def position(self) -> int:
        return next((_number(value) or 0 for key, value in self.parameters() if _key(key) in _PAGE | _OFFSET), 0)

    def uses_zero_based_pages(self) -> bool:
        return self.zero_based or any(_key(key) in _PAGE and _number(value) == 0 for key, value in self.parameters())


def _metadata(data: Any, depth: int = 0) -> dict[str, Any]:
    if not isinstance(data, dict) or depth >= 5:
        return {}
    values = {_key(k): v for k, v in data.items()}
    for key, child in data.items():
        if isinstance(child, dict) and (_key(key) in _META or "pageInfo" in child or "pagination" in child):
            for nested_key, value in _metadata(child, depth + 1).items():
                values.setdefault(nested_key, value)
    return values


def _number(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 12:
        return int(value)
    return None


def next_api_request(request: ApiRequest, data: Any, headers: dict[str, str]) -> tuple[ApiRequest | None, str]:
    """Return a discovered continuation or the reason the sequence ended."""
    meta = _metadata(data)
    params = {_key(key): (key, value) for key, value in request.parameters()}
    more = next((meta[k] for k in ("hasmore", "hasnextpage", "hasnext") if isinstance(meta.get(k), bool)), None)
    if more is False or collection_rows(data) == []:
        return None, "complete"

    next_link = httpx.Response(200, headers=headers).links.get("next", {}).get("url") or next(
        (meta[k] for k in ("nexturl", "nextpageurl", "nextlink") if meta.get(k)), None,
    )
    link_is_explicit = bool(next_link)
    next_link = next_link or meta.get("nextpage") or meta.get("next")
    if isinstance(next_link, dict):
        next_link = next_link.get("href") or next_link.get("url")
        link_is_explicit = bool(next_link)
    if isinstance(next_link, str) and not next_link.isdecimal() and (link_is_explicit or any(c in next_link for c in "/?=")):
        try:
            target = urlsplit(urljoin(request.url, next_link))
        except ValueError:
            return None, "invalid_next_url"
        original = urlsplit(request.url)
        if (target.scheme, target.netloc) != (original.scheme, original.netloc):
            return None, "next_url_changed_origin"
        values = parse_qsl(target.query, keep_blank_values=True)
        supplied = {_key(key) for key, _ in values}
        filters = [(key, value) for key, value in parse_qsl(original.query, keep_blank_values=True)
                   if _key(key) not in supplied | _POSITION]
        query = target.query
        if filters:
            query = "&".join(filter(None, (target.query, urlencode(filters))))
        return replace(request, url=urlunsplit(target._replace(query=query, fragment=""))), ""

    token_keys = ("nextcursor", "nextpagetoken", "nextcontinuationtoken", "continuationtoken", "continuation", "endcursor")
    token_key = next((key for key in token_keys if isinstance(meta.get(key), (str, int)) and meta[key]), None)
    if token_key and (token_key != "endcursor" or more is True):
        cursor = next((key for key in params if key in _CURSOR), None)
        if cursor is None:
            advertised = next((key for key in data if _key(key) == token_key), None) if isinstance(data, dict) else None
            if token_key in ("nextcursor", "endcursor"):
                cursor = "after" if request.body is not None else "cursor"
            else:
                cursor = (advertised[4:5].lower() + advertised[5:] if advertised and advertised.lower().startswith("next")
                          else advertised or ("pageToken" if token_key == "nextpagetoken" else "continuationToken"))
        return request.with_parameter(params.get(cursor, (cursor, None))[0], meta[token_key]), ""

    # An explicit null next token ends a cursor sequence unless the API says otherwise.
    terminal_keys = (*token_keys[:-1], "nexturl", "nextpageurl", "nextlink", "nextpage", "next")
    if more is not True and any(key in meta and meta[key] in (None, "") for key in terminal_keys):
        return None, "complete"
    request_page = next((params[k] for k in params if k in _PAGE), None)
    request_offset = next((params[k] for k in params if k in _OFFSET), None)
    size = next((_number(meta[k]) for k in ("limit", "pagesize", "perpage") if k in meta), None)
    size = size or next((_number(params[k][1]) for k in params if k in _LIMIT), None) or request.page_size
    count = len(collection_rows(data) or [])
    total = next((_number(meta[k]) for k in ("total", "totalcount", "totalrecords", "totalitems") if k in meta), None)
    if total is None:
        total = request.total_records
    total_pages = _number(meta.get("totalpages"))
    if total_pages is None:
        total_pages = request.total_pages
    request = replace(request, total_pages=total_pages, total_records=total, page_size=size)
    next_page = _number(meta.get("nextpage", meta.get("nextpagenumber", meta.get("next"))))
    if request_offset or "offset" in meta or "nextoffset" in meta:
        key, value = request_offset or ("offset", meta.get("offset", 0))
        offset = _number(value)
        next_offset = _number(meta.get("nextoffset"))
        if offset is not None:
            step = size or count
            if total is not None and offset + step >= total:
                return None, "complete"
            if next_offset is not None or more or total is not None:
                if next_offset is not None or step:
                    return request.with_parameter(key, next_offset if next_offset is not None else offset + step), ""
    page = next((_number(meta[k]) for k in ("page", "pagenumber", "currentpage", "pageindex") if k in meta), None)
    if page is None and request_page:
        page = _number(request_page[1])
    if page is None and total_pages is not None and request_page is None:
        page = 1
    if page is not None or next_page is not None:
        key = request_page[0] if request_page else next((k for k in (data if isinstance(data, dict) else {}) if _key(k) in _PAGE), "page")
        zero_based = request.uses_zero_based_pages() or _key(key) == "pageindex" or page == 0
        consumed = page + int(zero_based) if page is not None else None
        if consumed is not None and (
            (total_pages is not None and consumed >= total_pages)
            or (total is not None and size and (consumed - 1) * size + count >= total)
        ):
            return None, "complete"
        if next_page is not None or more or total_pages is not None or (total is not None and size):
            updated = replace(request, zero_based=zero_based)
            return updated.with_parameter(key, next_page if next_page is not None else page + 1), ""
    return None, "pagination_parameters_unavailable" if more else "complete"
