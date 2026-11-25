"""gallery-dl wrapper (images, carousels, boards). Runs as a subprocess so
each job gets its own isolated configuration."""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

from ..config import Config
from .media import DownloadError, MediaFile, kind_for, media_files_in

log = logging.getLogger(__name__)


async def gallery_download(config: Config, url: str, platform: str, workdir: Path,
                           *, limit: int, cookie: Path | None = None, timeout: float = 600) -> list[MediaFile]:
    out_dir = workdir / "gallery"
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-m", "gallery_dl",
        "--no-mtime",            # mtime = download order, used for sorting
        "--no-part",
        "--write-metadata",
        "-D", str(out_dir),
        "--range", f"1-{limit}",
        "--filesize-max", str(config.max_file_size),
    ]
    if proxy := config.proxy_for(platform):
        cmd += ["--proxy", proxy]
    if cookie:
        cmd += ["--cookies", str(cookie)]
    if platform == "twitter":
        cmd += ["-o", "extractor.twitter.quoted=false", "-o", "extractor.twitter.conversations=false",
                "-o", "extractor.twitter.cards=false"]
    if platform == "tiktok":
        cmd += ["-o", "extractor.tiktok.audio=false", "-o", "extractor.tiktok.previews=false"]
    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise DownloadError("err_timeout", detail=f"gallery-dl timeout {url}")

    files = media_files_in(out_dir)
    if platform in {"tiktok", "twitter"}:
        files = [p for p in files if kind_for(p) in {"photo", "video", "animation"}]
    if not files or (proc.returncode and platform in {"tiktok", "twitter"}):
        err = stderr.decode(errors="replace")
        log.info("gallery-dl failed (%s) for %s", proc.returncode, platform)
        low = err.lower()
        if "login" in low or "authorization" in low or "401" in low or "403" in low:
            raise DownloadError("err_ig_login" if platform == "instagram" else "err_login",
                                detail=f"{platform}: gallery-dl exited {proc.returncode}")
        raise DownloadError("err_no_media", detail=f"{platform}: gallery-dl exited {proc.returncode}")
    result = []
    expected = 0
    for path in files:
        info = {}
        try:
            data = json.loads(path.with_name(path.name + ".json").read_text())
            if isinstance(data, dict):
                info = data
        except (OSError, ValueError):
            pass
        if platform == "tiktok":
            photos = (info.get("imagePost") or {}).get("images", [])
            if isinstance(photos, list):
                expected = max(expected, len(photos))
        description = info.get("description") or info.get("content") or info.get("desc")
        result.append(MediaFile(path=path, kind=kind_for(path),
                                title=info.get("title") if isinstance(info.get("title"), str) else None,
                                description=description if isinstance(description, str) else None))
    if expected and len(result) != expected:
        raise DownloadError("err_too_large_or_empty")
    return result
