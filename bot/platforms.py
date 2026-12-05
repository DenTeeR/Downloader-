"""Link parsing: find the URL in a message, tell which platform it belongs to,
expand short links, and build a stable cache key."""
from __future__ import annotations

import re
from enum import Enum
from urllib.parse import parse_qs, urlparse

import httpx

# Stops at whitespace, quotes and Persian/Arabic punctuation that often follows a link.
URL_RE = re.compile(r"https?://[^\s<>\"'«»،؛]+", re.IGNORECASE)


class Platform(str, Enum):
    YOUTUBE = "youtube"
    INSTAGRAM = "instagram"
    PINTEREST = "pinterest"
    SPOTIFY = "spotify"
    SOUNDCLOUD = "soundcloud"
    TIKTOK = "tiktok"
    TWITTER = "twitter"
    DEEZER = "deezer"
    PORNHUB = "pornhub"
    BEEG = "beeg"
    XNXX = "xnxx"
    XVIDEOS = "xvideos"
    YOUPORN = "youporn"
    EPORNER = "eporner"
    TIKPORN = "tikporn"


ADULT_PLATFORMS = (Platform.PORNHUB, Platform.BEEG, Platform.XNXX, Platform.XVIDEOS,
                   Platform.YOUPORN, Platform.EPORNER, Platform.TIKPORN)


PLATFORM_LABELS = {
    Platform.YOUTUBE: "یوتیوب",
    Platform.INSTAGRAM: "اینستاگرام",
    Platform.PINTEREST: "پینترست",
    Platform.SPOTIFY: "اسپاتیفای",
    Platform.SOUNDCLOUD: "ساندکلود",
    Platform.TIKTOK: "تیک‌تاک",
    Platform.TWITTER: "X",
    Platform.DEEZER: "دیزر",
    **{platform: platform.value.upper() for platform in ADULT_PLATFORMS},
}

_DOMAINS: dict[Platform, tuple[str, ...]] = {
    Platform.YOUTUBE: ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    Platform.INSTAGRAM: ("instagram.com", "instagr.am", "ddinstagram.com"),
    Platform.PINTEREST: ("pinterest.com", "pin.it"),
    Platform.SPOTIFY: ("spotify.com", "spotify.link", "spotify.app.link"),
    Platform.SOUNDCLOUD: ("soundcloud.com", "snd.sc", "soundcloud.app.goo.gl"),
    Platform.TIKTOK: ("tiktok.com",),
    Platform.TWITTER: ("x.com", "twitter.com"),
    Platform.DEEZER: ("deezer.com",),
    **{platform: (f"{platform.value}.com",) for platform in ADULT_PLATFORMS},
    Platform.TIKPORN: ("tik.porn",),
}

# Short-link hosts that must be expanded before the URL can be processed.
_SHORT_HOSTS = ("pin.it", "spotify.link", "spotify.app.link", "on.soundcloud.com", "snd.sc",
                "soundcloud.app.goo.gl")

_SPOTIFY_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/|embed/)?"
    r"(track|album|playlist|artist)/([A-Za-z0-9]{22})"
)
_YOUTUBE_ID_RE = re.compile(
    r"(?:v=|/shorts/|/live/|/embed/|youtu\.be/|/v/)([A-Za-z0-9_-]{11})"
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)


def extract_url(text: str | None) -> str | None:
    if not text:
        return None
    match = URL_RE.search(text)
    return match.group(0).rstrip(".,;!?)]}") if match else None


def _host(url: str) -> str:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
            return ""
        host = (parsed.hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def detect_platform(url: str) -> Platform | None:
    host = _host(url)
    for platform, domains in _DOMAINS.items():
        if any(_host_matches(host, d) for d in domains):
            return platform
    # Country domains such as pinterest.de, pinterest.co.uk, ir.pinterest.com
    if re.search(r"(^|\.)pinterest\.[a-z.]+$", host):
        return Platform.PINTEREST
    return None


def is_short_link(url: str) -> bool:
    host = _host(url)
    if host in {"vm.tiktok.com", "vt.tiktok.com"} or (
        host == "tiktok.com" and urlparse(url).path.startswith("/t/")
    ):
        return True
    if _host_matches(host, "instagram.com") and urlparse(url).path.startswith("/share/"):
        return True  # instagram.com/share/... redirects to the real post
    return any(_host_matches(host, h) for h in _SHORT_HOSTS)


async def expand_short_link(url: str, proxy: str | None = None) -> str:
    """Follow redirects of short links (pin.it, spotify.link, on.soundcloud.com...)."""
    if not is_short_link(url):
        return url
    platform = detect_platform(url)
    if not platform:
        return url
    try:
        async with httpx.AsyncClient(timeout=10, proxy=proxy, headers={"User-Agent": USER_AGENT}) as client:
            for _ in range(4):
                async with client.stream("GET", url) as response:
                    target = response.next_request
                    if target is None:
                        if platform is Platform.SPOTIFY and not spotify_parts(url):
                            page = bytearray()
                            async for data in response.aiter_bytes(chunk_size=16384):
                                page.extend(data)
                                if len(page) >= 512 * 1024:
                                    break
                            match = _SPOTIFY_RE.search(page.decode(errors="replace"))
                            if match:
                                return f"https://open.spotify.com/{match[1]}/{match[2]}"
                        return url
                    address = str(target.url)
                    if target.url.scheme != "https" or target.url.userinfo or (
                        detect_platform(address) is not platform
                    ):
                        return url
                    if platform is Platform.TIKTOK and target.url.host not in {
                        "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
                    }:
                        return url
                    url = address
                    if not is_short_link(url) and not (
                        platform is Platform.SPOTIFY and not spotify_parts(url)
                    ):
                        return url
    except httpx.HTTPError:
        pass
    return url


def canonical_social_post(platform: Platform, url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        return None
    host = _host(url)
    path = parsed.path.rstrip("/")
    if platform is Platform.TIKTOK and host in {"tiktok.com", "m.tiktok.com"}:
        if re.fullmatch(r"/(?:@[\w.]+/(?:video|photo)|share/video)/[0-9]+", path, re.ASCII):
            return f"https://www.tiktok.com{path}"
    elif platform is Platform.TWITTER and host in {
        "x.com", "mobile.x.com", "twitter.com", "mobile.twitter.com", "m.twitter.com"
    }:
        match = re.fullmatch(r"/(?:[A-Za-z0-9_]+|i/web)/status/([0-9]+)(?:/(?:photo|video)/[0-9]+)?", path)
        if match:
            return f"https://x.com/i/status/{match[1]}"
    return None


def spotify_parts(url: str) -> tuple[str, str] | None:
    """Return (kind, id) for a Spotify track/album/playlist URL."""
    match = _SPOTIFY_RE.search(url)
    return (match.group(1), match.group(2)) if match else None


def youtube_id(url: str) -> str | None:
    match = _YOUTUBE_ID_RE.search(url)
    return match.group(1) if match else None


def is_youtube_playlist_only(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.path.rstrip("/") == "/playlist" and "list" in parse_qs(parsed.query)


def cache_key(platform: Platform, url: str, option: str = "") -> str:
    """A stable key for the same content, ignoring tracking query params."""
    if platform is Platform.YOUTUBE and (vid := youtube_id(url)):
        base = f"yt:{vid}"
    elif platform is Platform.SPOTIFY and (parts := spotify_parts(url)):
        base = f"sp:{parts[0]}:{parts[1]}"
    else:
        parsed = urlparse(url)
        base = f"{platform.value}:{_host(url)}{parsed.path.rstrip('/')}"
    return f"{base}:{option}" if option else base
