"""Turn whatever cookie export an admin sends (cookies.txt, Cookie-Editor JSON,
or a raw "name=value; ..." header) into the Netscape file yt-dlp/gallery-dl use.
Only cookies of the chosen site are kept."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar
import time
from dataclasses import dataclass

from ..config import Config
from .media import DownloadError

DOMAINS = {
    "instagram": "instagram.com",
    "youtube": "youtube.com",
    "pinterest": "pinterest.com",
    "tiktok": "tiktok.com",
    "twitter": "x.com",
    "soundcloud": "soundcloud.com",
}
SITE = {"instagram": "instagram.com", "youtube": "youtube.com",
        "pinterest": "pinterest.com", "soundcloud": "soundcloud.com",
        "tiktok": "tiktok.com", "twitter": "x.com"}
SESSION_COOKIES = {
    "instagram": {"sessionid"},
    "youtube": {"SID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO"},
    "pinterest": {"_pinterest_sess"},
    "soundcloud": {"oauth_token"},
    "tiktok": {"sessionid", "sessionid_ss", "sid_tt"},
    "twitter": {"auth_token"},
}
for service, base in (("instagram_stories", "instagram"), ("instagram_checker", "instagram"),
                      ("youtube_checker", "youtube")):
    DOMAINS[service] = DOMAINS[base]
    SITE[service] = SITE[base]
    SESSION_COOKIES[service] = SESSION_COOKIES[base]

HEADER = "# Netscape HTTP Cookie File\n# Saved by the downloader bot\n\n"


class CookieError(ValueError):
    pass


@dataclass
class ParsedCookies:
    text: str
    count: int
    has_session: bool
    account: str


def _matches(domain: str, platform: str) -> bool:
    host = domain.lstrip(".").lower()
    base = DOMAINS[platform]
    return host == base or host.endswith("." + base) or (
        platform == "pinterest" and re.fullmatch(r"(?:[a-z0-9-]+\.)*pinterest\.(?:[a-z]{2}|co\.[a-z]{2}|com\.[a-z]{2})", host)
    )


def _line(domain: str, subdomains: bool, path: str, secure: bool, expires: int,
          name: str, value: str) -> str:
    return "\t".join([domain, "TRUE" if subdomains else "FALSE", path or "/",
                      "TRUE" if secure else "FALSE", str(expires), name, value])


def _from_json(raw: str, platform: str) -> list[tuple[str, str]]:
    data = json.loads(raw)
    if isinstance(data, dict):
        data = data.get("cookies", [])
    if not isinstance(data, list):
        raise CookieError("ساختار JSON شناخته نشد.")
    lines = []
    for c in data:
        if not isinstance(c, dict) or "name" not in c or "domain" not in c:
            continue
        domain = str(c["domain"])
        if not _matches(domain, platform):
            continue
        host_only = bool(c.get("hostOnly", False))
        if not host_only and not domain.startswith("."):
            domain = "." + domain
        expires = int(float(c.get("expirationDate") or c.get("expires") or 0))
        lines.append((c["name"], _line(domain, not host_only, c.get("path", "/"),
                                       bool(c.get("secure", True)), max(expires, 0),
                                       str(c["name"]), str(c.get("value", "")))))
    return lines


def _from_netscape(raw: str, platform: str) -> list[tuple[str, str]]:
    lines = []
    for line in raw.splitlines():
        line = line.strip("\r")
        bare = line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else line
        if not bare or bare.startswith("#"):
            continue
        parts = bare.split("\t")
        if len(parts) != 7:
            continue
        if _matches(parts[0], platform):
            lines.append((parts[5], line))
    return lines


def _from_header(raw: str, platform: str) -> list[tuple[str, str]]:
    domain = "." + SITE[platform]
    expires = 0
    lines = []
    for part in raw.replace("\n", ";").split(";"):
        if "=" not in part:
            continue
        name, value = (s.strip() for s in part.split("=", 1))
        if name:
            lines.append((name, _line(domain, True, "/", True, expires, name, value)))
    return lines


def parse_cookies(raw: str, platform: str) -> ParsedCookies:
    raw = raw.strip().lstrip("﻿")
    if not raw:
        raise CookieError("فایل خالی است.")
    if raw.startswith(("[", "{")):
        try:
            lines = _from_json(raw, platform)
        except (ValueError, TypeError, OverflowError) as exc:
            raise CookieError("فایل JSON قابل خواندن نیست.") from exc
    elif "\t" in raw:
        lines = _from_netscape(raw, platform)
    else:
        lines = _from_header(raw, platform)
    if not lines:
        raise CookieError(f"هیچ کوکی‌ای برای {SITE[platform]} در این فایل پیدا نشد.")
    now = time.time()
    valid = []
    sessions = []
    for name, line in lines:
        fields = line.split("\t")
        if len(fields) != 7 or not fields[4].isdigit() or "\n" in line or "\r" in line:
            continue
        if int(fields[4]) and int(fields[4]) <= now:
            continue
        valid.append(line)
        if name in SESSION_COOKIES[platform] and fields[6]:
            sessions.append(f"{name}={fields[6]}")
    if not valid:
        raise CookieError("کوکی معتبر یا منقضی‌نشده‌ای پیدا نشد.")
    account_data = "\n".join(sorted(sessions or valid))
    account = hashlib.sha256(account_data.encode()).hexdigest()[:24]
    return ParsedCookies(
        text=HEADER + "\n".join(valid) + "\n",
        count=len(valid),
        has_session=bool(sessions),
        account=account,
    )


MAX_COOKIE_BYTES = 1024 * 1024
MAX_ARCHIVE_BYTES = 5 * MAX_COOKIE_BYTES
AUTH_ERRORS = {"err_login", "err_ig_login", "err_yt_login", "err_yt_blocked"}
T = TypeVar("T")


def cookie_documents(data: bytes) -> list[str]:
    """Read a single export or a bounded ZIP without extracting paths."""
    try:
        if not zipfile.is_zipfile(io.BytesIO(data)):
            if len(data) > MAX_COOKIE_BYTES:
                raise CookieError("حجم فایل کوکی بیشتر از یک مگابایت است.")
            return [data.decode("utf-8-sig")]
        if len(data) > MAX_ARCHIVE_BYTES:
            raise CookieError("حجم فایل ZIP بیشتر از پنج مگابایت است.")
        values = []
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = [
                entry for entry in archive.infolist()
                if not entry.is_dir() and entry.filename.lower().endswith((".txt", ".json"))
                and not any(part.startswith(".") for part in entry.filename.split("/"))
            ]
            if not 1 <= len(members) <= 20:
                raise CookieError("فایل ZIP باید یک تا بیست فایل TXT یا JSON داشته باشد.")
            for entry in members:
                if entry.file_size > MAX_COOKIE_BYTES or entry.flag_bits & 1:
                    raise CookieError("فایل بزرگ یا رمزدار در ZIP پذیرفته نمی‌شود.")
                with archive.open(entry) as source:
                    content = source.read(MAX_COOKIE_BYTES + 1)
                if len(content) > MAX_COOKIE_BYTES:
                    raise CookieError("حجم فایل کوکی بیشتر از یک مگابایت است.")
                values.append(content.decode("utf-8-sig"))
        return values
    except (UnicodeError, zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        raise CookieError("فایل کوکی یا ZIP قابل خواندن نیست.") from exc


class CookiePool:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.last_used: dict[Path, float] = {}
        self.rejected: dict[Path, float] = {}

    def paths(self, platform: str) -> list[Path]:
        if platform not in SITE:
            return []
        paths = sorted((self.config.cookies_dir / platform).glob("*.txt"))
        if legacy := self.config.cookies_for(platform):
            paths.insert(0, legacy)
        return paths

    def save(self, platform: str, parsed: ParsedCookies) -> None:
        path = self.config.cookies_dir / platform / (parsed.account + ".txt")
        paths = self.paths(platform)
        if path not in paths and len(paths) >= 10:
            raise CookieError("ظرفیت این سرویس پر است. ابتدا یک کوکی حذف کنید.")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, filename = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                target.write(parsed.text)
            os.replace(filename, path)
        finally:
            Path(filename).unlink(missing_ok=True)
        self.rejected.pop(path, None)

    def delete(self, path: Path) -> None:
        path.unlink(missing_ok=True)
        self.rejected.pop(path, None)
        self.last_used.pop(path, None)

    def fallback_only(self) -> bool:
        return (self.config.cookies_dir / ".fallback-only").exists()

    def toggle_mode(self) -> None:
        path = self.config.cookies_dir / ".fallback-only"
        if self.fallback_only():
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o600)

    async def attempt(self, platform: str, run: Callable[[Path | None], Awaitable[T]]) -> T:
        now = time.monotonic()
        paths = sorted(self.paths(platform), key=lambda path: (
            self.rejected.get(path, -1) > now, self.last_used.get(path, -1),
        ))
        candidates = paths[:3]
        if not candidates or self.fallback_only():
            candidates.insert(0, None)
        for index, path in enumerate(candidates):
            try:
                if path is None:
                    return await run(None)
                try:
                    contents = path.read_bytes()
                except FileNotFoundError:
                    if index + 1 == len(candidates):
                        return await run(None)
                    continue
                self.last_used[path] = time.monotonic()
                with tempfile.TemporaryDirectory(prefix="dl-cookie-") as directory:
                    private = Path(directory) / "cookies.txt"
                    private.touch(mode=0o600)
                    private.write_bytes(contents)
                    result = await run(private)
                self.rejected.pop(path, None)
                return result
            except DownloadError as exc:
                if exc.key not in AUTH_ERRORS:
                    raise
                if path is not None:
                    self.rejected[path] = time.monotonic() + 6 * 3600
                if index + 1 == len(candidates):
                    raise
        raise AssertionError("No cookie candidate was tried")
