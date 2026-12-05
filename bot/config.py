"""Bot configuration, loaded from environment variables (or a .env file)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

MB = 1024 * 1024


@dataclass(frozen=True)
class Channel:
    """A channel users must join. `chat_id` is @username or -100... id."""

    chat_id: str
    link: str


@dataclass(frozen=True)
class Config:
    bot_token: str = field(repr=False)
    admin_ids: frozenset[int]
    force_join_channels: tuple[Channel, ...]
    bot_api_server: str | None
    max_file_size: int
    max_concurrent_downloads: int
    max_playlist_items: int
    download_dir: Path
    database_path: Path
    cookies_dir: Path
    proxy: str | None
    js_runtime: str
    youtube_pot_url: str | None
    cache_enabled: bool
    youtube_proxy: str | None = None
    gallery_proxy: str | None = None
    music_keep_format: bool = False
    enable_bot_updates: bool = False
    radio_targets: dict[int, str] = field(default_factory=dict, repr=False)
    local_api_shared_files: bool = False
    adult_bot_token: str | None = field(default=None, repr=False)

    def proxy_for(self, platform: str) -> str | None:
        specific = self.youtube_proxy if platform.startswith("youtube") else self.gallery_proxy
        return specific or self.proxy

    def cookies_for(self, platform: str) -> Path | None:
        """Return cookies/<platform>.txt if it exists (Netscape format)."""
        path = self.cookies_dir / f"{platform}.txt"
        return path if path.is_file() else None


def _parse_channels(raw: str) -> tuple[Channel, ...]:
    """Parse "@ch1, -1001234|https://t.me/+invite" into Channel objects."""
    channels = []
    for item in filter(None, (part.strip() for part in raw.split(","))):
        if "|" in item:
            chat_id, link = (s.strip() for s in item.split("|", 1))
        else:
            chat_id = item if item.startswith(("@", "-")) else f"@{item}"
            link = f"https://t.me/{chat_id.lstrip('@')}"
        channels.append(Channel(chat_id=chat_id, link=link))
    return tuple(channels)


def _bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN is not set. Copy .env.example to .env and fill it in.")

    api_server = os.getenv("BOT_API_SERVER", "").strip() or None
    # The public Bot API accepts uploads up to 50 MB; a local Bot API server up to 2000 MB.
    default_limit = 2000 if api_server else 50
    max_mb = int(os.getenv("MAX_FILE_SIZE_MB", "").strip() or default_limit)
    concurrency = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "3"))

    try:
        radio_targets = json.loads(os.getenv("RADIO_TARGETS", "").strip() or "{}")
        if not isinstance(radio_targets, dict):
            raise ValueError
        radio_targets = {int(chat): address for chat, address in list(radio_targets.items())[:3]}
    except (ValueError, TypeError) as exc:
        raise SystemExit("RADIO_TARGETS must be a JSON object keyed by Telegram chat ID.") from exc
    return Config(
        bot_token=token,
        admin_ids=frozenset(
            int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x
        ),
        force_join_channels=_parse_channels(os.getenv("FORCE_JOIN_CHANNELS", "")),
        bot_api_server=api_server,
        max_file_size=max_mb * MB,
        max_concurrent_downloads=max(1, min(8, concurrency)),
        max_playlist_items=int(os.getenv("MAX_PLAYLIST_ITEMS", "10")),
        download_dir=Path(os.getenv("DOWNLOAD_DIR", "downloads")).resolve(),
        database_path=Path(os.getenv("DATABASE_PATH", "data/bot.db")).resolve(),
        cookies_dir=Path(os.getenv("COOKIES_DIR", "cookies")).resolve(),
        proxy=os.getenv("PROXY", "").strip() or None,
        js_runtime=os.getenv("JS_RUNTIME", "deno").strip().lower() or "deno",
        youtube_pot_url=os.getenv("YOUTUBE_POT_URL", "").strip() or None,
        youtube_proxy=os.getenv("YOUTUBE_PROXY", "").strip() or None,
        radio_targets=radio_targets,
        enable_bot_updates=_bool(os.getenv("ENABLE_BOT_UPDATES"), False),
        music_keep_format=_bool(os.getenv("MUSIC_KEEP_FORMAT"), False),
        gallery_proxy=os.getenv("GALLERY_PROXY", "").strip() or None,
        cache_enabled=_bool(os.getenv("CACHE_ENABLED"), True),
        local_api_shared_files=bool(api_server) and _bool(os.getenv("LOCAL_API_SHARED_FILES"), False),
        adult_bot_token=os.getenv("ADULT_SECOND_BOT_TOKEN", "").strip() or None,
    )
