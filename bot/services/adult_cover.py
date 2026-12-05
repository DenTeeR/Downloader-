"""Small first-party cover images, normalized before Telegram upload."""
from __future__ import annotations

import asyncio
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .media import make_thumbnail

COVER_DOMAINS = {
    "beeg": ("beeg.com", "externulls.com"),
    "xvideos": ("xvideos.com", "xvideos-cdn.com"),
    "xnxx": ("xnxx.com", "xnxx-cdn.com"),
    "tikporn": ("tik.porn",),
}
PAGE_LIMIT = 1024 * 1024
IMAGE_LIMIT = 3 * 1024 * 1024


class PageCover(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.images: list[str] = []

    def handle_starttag(self, tag: str, attributes: list) -> None:
        if tag != "meta" or len(self.images) >= 4:
            return
        attrs = dict(attributes)
        if (attrs.get("property") or attrs.get("name")) in {"og:image", "twitter:image", "twitter:image:src"}:
            if value := attrs.get("content"):
                self.images.append(value)


def trusted_image(address: str, domains: tuple[str, ...]) -> bool:
    try:
        parts = urlsplit(address)
        host = parts.hostname or ""
        return (len(address) <= 4096 and parts.scheme == "https" and parts.netloc == host
                and any(host == domain or host.endswith("." + domain) for domain in domains))
    except ValueError:
        return False


async def read_response(client: httpx.AsyncClient, address: str, limit: int) -> bytes:
    try:
        async with client.stream("GET", address) as response:
            response.raise_for_status()
            output = bytearray()
            async for data in response.aiter_bytes(chunk_size=65536):
                output.extend(data)
                if len(output) > limit:
                    return b""
            return bytes(output)
    except httpx.HTTPError:
        return b""


async def fetch_cover(service: str, page: str, info: dict, directory: Path, proxy: str | None) -> Path | None:
    domains = COVER_DOMAINS.get(service)
    if not domains:
        return None
    links = [info.get("thumbnail"), *(entry.get("url") for entry in info.get("thumbnails") or []
                                     if isinstance(entry, dict))]
    source = directory / "cover-input"
    output = directory / "cover.jpg"
    try:
        async with asyncio.timeout(12):
            async with httpx.AsyncClient(proxy=proxy, timeout=5, follow_redirects=False) as client:
                for fallback in (False, True):
                    if fallback:
                        parser = PageCover()
                        parser.feed((await read_response(client, page, PAGE_LIMIT)).decode(errors="replace"))
                        links = parser.images
                    for candidate in links[:4]:
                        if not isinstance(candidate, str):
                            continue
                        address = urljoin(page, candidate)
                        if trusted_image(address, domains) and (
                            data := await read_response(client, address, IMAGE_LIMIT)
                        ):
                            source.write_bytes(data)
                            if await make_thumbnail(source, output, from_video=False):
                                return output
    except (TimeoutError, OSError, ValueError):
        return None
    return None
