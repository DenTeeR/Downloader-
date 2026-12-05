"""Find canonical XVideos and XNXX video pages from first-party search results."""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit

import httpx

from ..platforms import Platform
from .adult import HOSTS, adult_video
from .media import DownloadError

SEARCH_SITES = {Platform.XNXX, Platform.XVIDEOS}
PAGE_LIMIT = 2 * 1024 * 1024


def query_from_link(site: Platform, url: str) -> str | None:
    if site not in SEARCH_SITES:
        return None
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.fragment:
        return None
    if parsed.hostname not in {HOSTS[site], f"www.{HOSTS[site]}", f"amp.{HOSTS[site]}"}:
        return None
    if site is Platform.XNXX and (match := re.fullmatch(r"/search/([^/]+)/?", parsed.path)):
        return unquote(match[1]).replace("+", " ")
    if site is Platform.XVIDEOS and parsed.path in {"", "/", "/search"}:
        return parse_qs(parsed.query).get("k", [None])[0]
    return None


class SearchPage(HTMLParser):
    def __init__(self, base: str, site: Platform) -> None:
        super().__init__(convert_charrefs=True)
        self.base, self.site = base, site
        self.entries: dict[str, str] = {}
        self.current: str | None = None

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag != "a" or len(self.entries) >= 32:
            return
        attrs = dict(attrs)
        try:
            href = urljoin(self.base, attrs.get("href") or "")
            parsed = urlsplit(href)
        except ValueError:
            return
        if parsed.netloc not in {HOSTS[self.site], f"www.{HOSTS[self.site]}"}:
            return
        if canonical := adult_video(self.site, href):
            self.current = canonical
            label = (attrs.get("title") or "").strip()
            if label or canonical not in self.entries:
                self.entries[canonical] = label[:120]

    def handle_data(self, data: str) -> None:
        if self.current and not self.entries[self.current] and (label := data.strip()):
            self.entries[self.current] = label[:120]

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self.current = None


async def search_videos(site: Platform, query: str, proxy: str | None) -> list[tuple[str, str]]:
    query = query.strip()[:100]
    if not query or site not in SEARCH_SITES:
        return []
    host = f"https://www.{HOSTS[site]}"
    url = f"{host}/search/{quote(query, safe='')}" if site is Platform.XNXX else f"{host}/?{urlencode({'k': query})}"
    try:
        async with httpx.AsyncClient(proxy=proxy, timeout=12, follow_redirects=False) as client:
            async with client.stream("GET", url, headers={"Accept": "text/html"}) as response:
                response.raise_for_status()
                parser = SearchPage(host, site)
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    content.extend(chunk)
                    if len(content) >= PAGE_LIMIT:
                        break
                parser.feed(content[:PAGE_LIMIT].decode("utf-8", errors="replace"))
    except (httpx.HTTPError, ValueError) as exc:
        raise DownloadError("err_download") from exc
    return list(parser.entries.items())
