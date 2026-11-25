"""Publish an explicitly enabled gallery to Telegraph and its public file host."""
from __future__ import annotations

import json
from urllib.parse import urlparse

import httpx

from ..config import MB
from .media import DownloadError, MediaFile


async def publish_article(files: list[MediaFile], title: str, description: str,
                          proxy: str | None = None) -> str:
    if not files or any(item.size > 200 * MB for item in files):
        raise DownloadError("err_article")
    nodes: list[dict] = []
    if description:
        nodes.append({"tag": "p", "children": [description[:3000]]})
    try:
        async with httpx.AsyncClient(timeout=120, proxy=proxy) as client:
            fallback = False
            for item in files:
                address = ""
                with item.path.open("rb") as source:
                    if not fallback:
                        response = await client.post("https://catbox.moe/user/api.php",
                                                     data={"reqtype": "fileupload"},
                                                     files={"fileToUpload": source})
                        if response.status_code == 412:
                            fallback = True
                        else:
                            address = response.raise_for_status().text.strip()
                    if fallback:
                        source.seek(0)
                        response = await client.post("https://qu.ax/upload.php", files={"files[]": source})
                        address = response.raise_for_status().json()["files"][0]["url"]
                parsed = urlparse(address)
                host = "qu.ax" if fallback else "files.catbox.moe"
                if parsed.scheme != "https" or parsed.netloc != host:
                    raise ValueError("Invalid media host response")
                tag = "video" if item.kind == "video" else "img"
                nodes.append({"tag": tag, "attrs": {"src": address}})
            account = await client.post("https://api.telegra.ph/createAccount",
                                        data={"short_name": "Downloader"})
            token = account.raise_for_status().json()["result"]["access_token"]
            page = await client.post("https://api.telegra.ph/createPage", data={
                "access_token": token, "title": title[:100] or "Downloader",
                "content": json.dumps(nodes, ensure_ascii=False),
            })
            address = page.raise_for_status().json()["result"]["url"]
            parsed = urlparse(address)
            if parsed.scheme != "https" or parsed.netloc != "telegra.ph":
                raise ValueError("Invalid article response")
            return address
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        raise DownloadError("err_article") from exc
