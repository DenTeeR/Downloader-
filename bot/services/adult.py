"""Single-video URL validation for explicitly enabled adult services."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from ..config import Config
from ..database import Database
from ..platforms import Platform

PATTERNS = {
    Platform.TIKPORN: r"/video/[0-9]{1,18}",
    Platform.PORNHUB: r"/(?:embed/[A-Za-z0-9]+|view_video\.php)",
    Platform.BEEG: r"/(?:video/)?-?[0-9]{1,25}",
    Platform.XNXX: r"/(?:amp/)?video-?[A-Za-z0-9]+(?:/[A-Za-z0-9_.-]+)?",
    Platform.XVIDEOS: r"/(?:video\.?[A-Za-z0-9]+(?:/[A-Za-z0-9_.-]+)?|embedframe/[0-9]+)",
    Platform.YOUPORN: r"/(?:watch|embed)/[0-9]+(?:/[A-Za-z0-9_.-]+)?",
    Platform.EPORNER: r"/(?:hd-porn/|embed/|video-)[A-Za-z0-9]+(?:/[A-Za-z0-9_.-]+)?",
}

HOSTS = {
    Platform.TIKPORN: "tik.porn",
    Platform.PORNHUB: "pornhub.com", Platform.BEEG: "beeg.com", Platform.XNXX: "xnxx.com",
    Platform.XVIDEOS: "xvideos.com", Platform.YOUPORN: "youporn.com", Platform.EPORNER: "eporner.com",
}


def adult_video(platform: Platform, url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
        return None
    path = parsed.path.rstrip("/")
    if not re.fullmatch(PATTERNS[platform], path):
        return None
    host = "www." + HOSTS[platform]
    if platform is Platform.TIKPORN:
        if parsed.netloc not in {"tik.porn", "www.tik.porn"}:
            return None
        return f"https://tik.porn{path}"
    if platform is Platform.PORNHUB:
        ids = parse_qs(parsed.query).get("viewkey", [])
        video_id = path.split("/")[-1] if path.startswith("/embed/") else ids[0] if ids else ""
        if not re.fullmatch(r"[A-Za-z0-9]{4,30}", video_id):
            return None
        return f"https://{host}/view_video.php?viewkey={video_id}"
    if platform is Platform.XNXX:
        path = path.removeprefix("/amp") + "/"
    return f"https://{host}{path}"


async def adult_allowed(db: Database, config: Config, service: str, user: int, chat: int) -> bool:
    if await db.get_setting(f"adult:{service}") != "on":
        return False
    if chat < 0 and await db.get_setting("adult:groups") == "off":
        return False
    return await db.get_setting("adult:admins") == "off" or await db.is_admin(user, config)
