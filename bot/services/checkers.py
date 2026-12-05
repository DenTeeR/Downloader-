"""Read a bounded window of recent posts from a configured public account."""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .downloader import Downloader
from .media import DownloadError
from .youtube_posts import fetch_channel_posts

IG_USER = re.compile(r"[A-Za-z0-9._]{1,30}")
YT_USER = re.compile(r"(?:@[\w.-]{1,60}|UC[A-Za-z0-9_-]{22})")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


def account(service: str, value: str) -> str | None:
    value = value.strip()
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if service == "instagram":
        if parsed.scheme and parsed.hostname in {"www.instagram.com", "instagram.com"}:
            value = parsed.path.strip("/")
        value = value.removeprefix("@")
        if IG_USER.fullmatch(value):
            return value.casefold()
    else:
        if parsed.scheme and parsed.hostname in {"www.youtube.com", "youtube.com", "m.youtube.com"}:
            segments = parsed.path.strip("/").split("/")
            value = segments[1] if len(segments) >= 2 and segments[0] == "channel" else segments[0]
        if value and not value.startswith(("@", "UC")):
            value = "@" + value
        if YT_USER.fullmatch(value):
            return value
    return None


async def recent_instagram(downloader: Downloader, name: str, kind: str = "posts") -> list[str]:
    if kind == "all":
        posts = await recent_instagram(downloader, name, "posts")
        return posts + await recent_instagram(downloader, name, "stories")
    stories = kind == "stories"

    async def scan(cookie: Path | None) -> list[str]:
        cmd = [sys.executable, "-m", "gallery_dl", "--dump-json", "--range", "1-100" if stories else "1-24",
               "-o", "extractor.instagram.videos=true", "-o", "extractor.instagram.audio=false"]
        if proxy := downloader.config.proxy_for("instagram"):
            cmd += ["--proxy", proxy]
        if cookie:
            cmd += ["--cookies", str(cookie)]
        cmd.append(f"https://www.instagram.com/stories/{name}/" if stories else
                   f"https://www.instagram.com/{name}/posts")
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        try:
            async with asyncio.timeout(45):
                output, errors = await proc.communicate()
        except (TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        if proc.returncode:
            if any(word in errors.lower() for word in (b"login", b"403", b"401", b"authorization")):
                raise DownloadError("err_ig_login")
            raise DownloadError("err_no_media")
        try:
            data = json.loads(output)
        except ValueError as exc:
            raise DownloadError("err_no_media") from exc
        matches = {}
        for entry in data:
            if not isinstance(entry, list) or entry[0] != 3 or len(entry) != 3:
                continue
            info = entry[2]
            if not isinstance(info, dict):
                continue
            shortcode = info.get("post_shortcode", "")
            username = (info.get("user") or {}).get("username", "")
            if username and username.casefold() != name.casefold():
                continue
            if stories:
                story_id = str(info.get("media_id", ""))
                if re.fullmatch(r"[0-9]{1,24}", story_id):
                    matches.setdefault(story_id, f"https://www.instagram.com/stories/{name}/{story_id}/")
            elif re.fullmatch(r"[A-Za-z0-9_-]{5,24}", shortcode):
                key = "reel" if info.get("product_type") == "clips" else "p"
                matches.setdefault(shortcode, f"https://www.instagram.com/{key}/{shortcode}/")
        return list(matches.values())

    return await downloader.cookies.attempt("instagram_checker", scan)


async def recent_youtube(downloader: Downloader, name: str, kind: str) -> list[str]:
    channel = "channel/" + name if name.startswith("UC") else name
    base = f"https://www.youtube.com/{channel}"
    options = ("videos", "shorts", "posts") if kind == "all" else (kind,)
    results = []
    for tab in options:
        if tab == "posts":
            results.extend(await fetch_channel_posts(base, downloader.config, downloader.cookies))
            continue
        data = await downloader.ytdlp.extract(f"{base}/{tab}", "youtube_checker", flat=True, limit=24)
        for entry in data.get("entries") or []:
            if not isinstance(entry, dict) or not VIDEO_ID.fullmatch(entry.get("id") or ""):
                continue
            if entry.get("live_status") in {"is_live", "is_upcoming"}:
                continue
            prefix = "shorts/" if tab == "shorts" else "watch?v="
            results.append("https://www.youtube.com/" + prefix + entry["id"])
    return list(dict.fromkeys(results))
