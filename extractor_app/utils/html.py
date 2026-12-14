"""Secret-safe HTML parsing helper."""

from __future__ import annotations

from bs4 import BeautifulSoup


def make_soup(html_content: str) -> BeautifulSoup:
    """Parses HTML using lxml when installed, falling back to html.parser."""
    try:
        return BeautifulSoup(html_content or "", "lxml")
    except Exception:
        return BeautifulSoup(html_content or "", "html.parser")
