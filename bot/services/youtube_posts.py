"""Fetch the text and native image attachments of one YouTube community post."""
from __future__ import annotations

import http.cookiejar
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from ..config import Config
from ..platforms import USER_AGENT, Platform, detect_platform
from .cookies import CookiePool
from .media import DownloadError, MediaFile, finalize

PAGE_HOSTS = {"www.youtube.com", "youtube.com", "m.youtube.com"}
IMAGE_HOSTS = {"yt3.ggpht.com", "yt3.googleusercontent.com"}
POST_ID = re.compile(r"/post/(Ug[A-Za-z0-9_-]{8,100})/?")
INITIAL = re.compile(r'(?:\bytInitialData|\["ytInitialData"\])\s*=\s*')


@dataclass
class Post:
    text: str
    images: list[str]
    files: list[MediaFile]


def youtube_post_id(url: str) -> str | None:
    if detect_platform(url) is not Platform.YOUTUBE:
        return None
    match = POST_ID.fullmatch(urlsplit(url).path)
    return match[1] if match else None


def _trusted(address: str, hosts: set[str]) -> bool:
    url = urlsplit(address)
    return url.scheme == "https" and url.netloc in hosts


def _parts(value) -> str:
    if not isinstance(value, dict):
        return ""
    return value.get("simpleText") or "".join(
        str(run.get("text", "")) for run in value.get("runs", []) if isinstance(run, dict)
    )


def parse_post(page: str, post_id: str) -> Post:
    try:
        start = INITIAL.search(page)
        tree = json.JSONDecoder().raw_decode(page, start.end())[0] if start else None
    except (ValueError, RecursionError) as exc:
        raise DownloadError("err_no_media") from exc
    stack = [tree]
    matches = []
    for _ in range(100_000):
        if not stack:
            break
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        if not isinstance(node, dict):
            continue
        for key in ("backstagePostRenderer", "postRenderer"):
            value = node.get(key)
            if isinstance(value, dict) and value.get("postId") == post_id:
                if value not in matches:
                    matches.append(value)
                if len(matches) > 1:
                    raise DownloadError("err_no_media")
        stack.extend(value for value in node.values() if isinstance(value, (dict, list)))
    if not matches or stack:
        raise DownloadError("err_yt_login")
    post = matches[0]
    description = _parts(post.get("contentText"))
    attachment = post.get("backstageAttachment") or {}
    multi = attachment.get("postMultiImageRenderer")
    images = multi.get("images", []) if isinstance(multi, dict) else (
        [attachment] if "backstageImageRenderer" in attachment else []
    )
    if not isinstance(images, list) or len(images) > 20:
        raise DownloadError("err_no_media")
    urls = []
    for image in images:
        thumbs = image.get("backstageImageRenderer", {}).get("image", {}).get("thumbnails", [])
        valid = [entry for entry in thumbs if isinstance(entry, dict)
                 and isinstance(entry.get("url"), str) and _trusted(entry["url"], IMAGE_HOSTS)]
        if not valid:
            raise DownloadError("err_no_media")
        urls.append(max(valid, key=lambda entry: entry.get("width") or 0)["url"])
    if video := attachment.get("videoRenderer"):
        video_id = video.get("videoId", "")
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            description += f"\nhttps://www.youtube.com/watch?v={video_id}"
    if poll := attachment.get("pollRenderer"):
        for choice in poll.get("choices", [])[:10]:
            label = _parts(choice.get("text"))
            if label:
                description += f"\n▫️ {label}"
    return Post(description.strip(), urls, [])


async def _get(client: httpx.AsyncClient, url: str, hosts: set[str], limit: int,
               path: Path | None = None) -> bytes:
    for _ in range(4):
        if not _trusted(url, hosts):
            break
        async with client.stream("GET", url) as response:
            if response.next_request is not None:
                url = str(response.next_request.url)
                continue
            if response.status_code in {401, 403} and path is None:
                raise DownloadError("err_yt_login")
            response.raise_for_status()
            body = bytearray()
            if path:
                mime = response.headers.get("content-type", "").split(";")[0]
                if mime not in {"image/jpeg", "image/png", "image/webp"}:
                    raise DownloadError("err_no_media")
                destination = path.with_suffix({"image/jpeg": ".jpg",
                                                "image/png": ".png", "image/webp": ".webp"}[mime])
                with destination.open("wb") as output:
                    count = 0
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        count += len(chunk)
                        if count > limit:
                            raise DownloadError("err_too_large_or_empty")
                        output.write(chunk)
                return str(destination).encode()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                body.extend(chunk)
                if len(body) > limit:
                    raise DownloadError("err_no_media")
            return bytes(body)
    raise DownloadError("err_no_media")


async def fetch_post(post_id: str, config: Config, pool: CookiePool, work: Path,
                     service: str = "youtube") -> Post:
    async def run(cookie: Path | None) -> Post:
        jar = http.cookiejar.MozillaCookieJar(str(cookie)) if cookie else None
        try:
            if jar is not None:
                jar.load(ignore_discard=True)
            async with httpx.AsyncClient(timeout=20, proxy=config.proxy_for("youtube"),
                                         cookies=jar, headers={"User-Agent": USER_AGENT}) as client:
                raw = await _get(client, f"https://www.youtube.com/post/{post_id}", PAGE_HOSTS, 8 << 20)
                post = parse_post(raw.decode("utf-8", errors="replace"), post_id)
                for index, url in enumerate(post.images):
                    path = await _get(client, url, IMAGE_HOSTS, min(config.max_file_size, 10 << 20),
                                      work / str(index))
                    post.files.append(MediaFile(Path(path.decode()), "photo", description=post.text))
                post.files = await finalize(post.files)
                return post
        except (httpx.HTTPError, OSError, ValueError, AttributeError, TypeError) as exc:
            raise DownloadError("err_no_media") from exc

    return await pool.attempt(service, run)


async def fetch_channel_posts(channel: str, config: Config, pool: CookiePool) -> list[str]:
    """Read only URLs explicitly referenced as community posts in the selected tab."""
    async def run(cookie: Path | None) -> list[str]:
        jar = http.cookiejar.MozillaCookieJar(str(cookie)) if cookie else None
        try:
            if jar is not None:
                jar.load(ignore_discard=True)
            async with httpx.AsyncClient(timeout=20, proxy=config.proxy_for("youtube"), cookies=jar,
                                         headers={"User-Agent": USER_AGENT}) as client:
                raw = await _get(client, channel + "/posts", PAGE_HOSTS, 8 << 20)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise DownloadError("err_no_media") from exc
        page = raw.decode("utf-8", errors="replace")
        ids = dict.fromkeys(re.findall(r'"postId"\s*:\s*"(Ug[A-Za-z0-9_-]{8,100})"', page))
        return [f"https://www.youtube.com/post/{item}" for item in list(ids)[:24]]

    return await pool.attempt("youtube_checker", run)
