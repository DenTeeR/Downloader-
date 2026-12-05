"""Bounded media metadata for single-video TikPorn pages."""
from __future__ import annotations

import re
import struct
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from .media import DownloadError

PAGE_LIMIT = 2 * 1024 * 1024


def allowed(url: str, host: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc == host and not parts.fragment
    except ValueError:
        return False


class PlayerPage(HTMLParser):
    def __init__(self, identity: str) -> None:
        super().__init__(convert_charrefs=True)
        self.identity = identity
        self.poster = ""
        self.sources: list[str] = []
        self.inside = False
        self.in_title = False
        self.title = ""

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "title":
            self.in_title = True
        values = dict(attrs)
        if tag == "video":
            poster = values.get("poster") or ""
            self.inside = allowed(poster, "image-cdn.tik.porn") and bool(re.search(
                rf"^/video/[^?]*/{self.identity}/poster\.[a-zA-Z0-9]+$", urlsplit(poster).path
            ))
            if self.inside:
                self.poster = poster
        if self.inside and tag in {"source", "video"}:
            url = values.get("src") or ""
            if allowed(url, "video-cdn.tik.porn") and urlsplit(url).path.lower().endswith(".mp4"):
                if len(self.sources) < 8 and url not in self.sources:
                    self.sources.append(url)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        if tag == "video":
            self.inside = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title = (self.title + data)[:200]


def boxes(data: bytes):
    offset = 0
    while offset + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if size == 1 and offset + 16 <= len(data):
            size = struct.unpack_from(">Q", data, offset + 8)[0]
            header = 16
        if size == 0:
            size = len(data) - offset
        if size < header or offset + size > len(data):
            return
        yield kind, data[offset + header:offset + size]
        offset += size


def media_info(movie: bytes) -> dict:
    info = {"acodec": "none"}
    for kind, body in boxes(movie):
        if kind == b"mvhd" and body:
            try:
                scale, duration = (struct.unpack_from(">IQ", body, 20) if body[0] == 1 else
                                   struct.unpack_from(">II", body, 12))
                if scale:
                    info["duration"] = duration / scale
            except struct.error:
                continue
        if kind != b"trak":
            continue
        media = dict(boxes(dict(boxes(body)).get(b"mdia", b"")))
        role = media.get(b"hdlr", b"")[8:12]
        if role not in {b"soun", b"vide"}:
            continue
        table = dict(boxes(dict(boxes(media.get(b"minf", b""))).get(b"stbl", b"")))
        entries = list(boxes(table.get(b"stsd", b"")[8:]))
        if role == b"soun":
            info["acodec"] = entries[0][0].decode("ascii", "replace") if entries else "mp4a"
        elif entries and len(entries[0][1]) >= 28:
            codec, sample = entries[0]
            width, height = struct.unpack_from(">HH", sample, 24)
            if 1 <= width <= 8192 and 1 <= height <= 8192:
                info.update(width=max(width, height), height=min(width, height),
                            vcodec=codec.decode("ascii", "replace"))
    return info


def fetch_range(client: httpx.Client, url: str, start: int, length: int) -> tuple[bytes, int]:
    with client.stream("GET", url, headers={"Range": f"bytes={start}-{start + length - 1}",
                                           "Accept-Encoding": "identity"}) as response:
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
        if response.status_code != 206 or not match or int(match[1]) != start:
            raise ValueError("range unavailable")
        end, total = int(match[2]), int(match[3])
        if not start <= end < total or end - start + 1 > length:
            raise ValueError("unexpected range")
        chunks = bytearray()
        for block in response.iter_raw(chunk_size=8192):
            chunks.extend(block)
            if len(chunks) > length:
                raise ValueError("oversized range")
        if len(chunks) != end - start + 1:
            raise ValueError("truncated range")
        return bytes(chunks), total


def format_info(client: httpx.Client, url: str, deadline: float = float("inf")) -> dict | None:
    offset = 0
    for _ in range(32):
        if time.monotonic() >= deadline:
            return None
        header, total = fetch_range(client, url, offset, 16)
        if len(header) < 8:
            return None
        size, kind = struct.unpack_from(">I4s", header)
        width = 8
        if size == 1 and len(header) == 16:
            width, size = 16, struct.unpack_from(">Q", header, 8)[0]
        if size == 0:
            size = total - offset
        if size < width or offset + size > total:
            return None
        if kind == b"moov" and size <= PAGE_LIMIT:
            body = bytearray()
            for cursor in range(offset + width, offset + size, 65536):
                if time.monotonic() >= deadline:
                    return None
                length = min(65536, offset + size - cursor)
                part, _ = fetch_range(client, url, cursor, length)
                if len(part) != length:
                    return None
                body.extend(part)
            stream = media_info(bytes(body))
            if stream.get("height"):
                return {**stream, "url": url, "ext": "mp4", "protocol": "https", "filesize": total}
            return None
        offset += size
        if offset + 8 > total:
            return None
    return None


def inspect_video(url: str, proxy: str | None) -> dict:
    identity = urlsplit(url).path.rsplit("/", 1)[-1]
    parser = PlayerPage(identity)
    deadline = time.monotonic() + 35
    try:
        with httpx.Client(proxy=proxy, timeout=7, follow_redirects=False) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                content = bytearray()
                for block in response.iter_bytes(chunk_size=65536):
                    content.extend(block)
                    if len(content) >= PAGE_LIMIT or time.monotonic() >= deadline:
                        break
                parser.feed(content[:PAGE_LIMIT].decode("utf-8", errors="replace"))
            formats = []
            for index, source in enumerate(parser.sources, start=1):
                if time.monotonic() >= deadline:
                    break
                try:
                    if value := format_info(client, source, deadline):
                        formats.append({**value, "format_id": str(index)})
                except (httpx.HTTPError, ValueError):
                    continue
    except httpx.HTTPStatusError as exc:
        raise DownloadError("err_unavailable" if exc.response.status_code == 404 else "err_download") from exc
    except httpx.HTTPError as exc:
        raise DownloadError("err_download") from exc
    if not formats:
        raise DownloadError("err_no_media")
    return {"id": identity, "title": parser.title.strip() or "TikPorn", "webpage_url": url,
            "thumbnail": parser.poster, "duration": max(item.get("duration", 0) for item in formats),
            "formats": formats}
