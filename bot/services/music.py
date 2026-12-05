"""Public music catalogues used by the download menu."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from ..platforms import Platform, spotify_parts
from .downloader import Downloader, Job
from .media import DownloadError
from .spotify import SpotifyTrack


@dataclass
class Choice:
    title: str
    job: Job | None = None
    collection: str | None = None


@dataclass
class Catalog:
    title: str
    choices: list[Choice]
    batch: bool = True
    cover: str | None = None


class MusicCatalog:
    def __init__(self, downloader: Downloader) -> None:
        self.downloader = downloader

    async def deezer(self, path: str, **params) -> dict:
        try:
            async with httpx.AsyncClient(timeout=12, proxy=self.downloader.config.proxy_for("spotify")) as client:
                response = await client.get("https://api.deezer.com/" + path, params=params)
                value = response.raise_for_status().json()
                return value if isinstance(value, dict) else {}
        except (httpx.HTTPError, ValueError):
            return {}

    async def itunes(self, query: str, artist: bool = False) -> list[dict]:
        try:
            async with httpx.AsyncClient(timeout=12, proxy=self.downloader.config.proxy_for("spotify")) as client:
                response = await client.get("https://itunes.apple.com/search", params={
                    "term": query, "media": "music", "entity": "musicArtist" if artist else "song", "limit": 20,
                })
                return response.raise_for_status().json().get("results", [])
        except (httpx.HTTPError, ValueError, AttributeError):
            return []

    async def artist_spotify(self, name: str, deezer_id: str | None) -> str | None:
        query = name.replace("\\", " ").replace('"', " ")
        try:
            async with self.downloader.catalog_lock:
                await asyncio.sleep(max(0, self.downloader.catalog_next_request - time.monotonic()))
                self.downloader.catalog_next_request = time.monotonic() + 1
                async with httpx.AsyncClient(
                    timeout=7, proxy=self.downloader.config.proxy_for("spotify"),
                    headers={"User-Agent": "DownloaderBot/1.0 (https://github.com/DenTeeR/Downloader-)"},
                ) as client:
                    response = await client.get("https://musicbrainz.org/ws/2/artist/", params={
                        "query": f'artist:"{query}"', "limit": 4, "fmt": "json",
                    })
                    matches = [item for item in response.raise_for_status().json().get("artists", [])
                               if " ".join(str(item.get("name", "")).casefold().split())
                               == " ".join(name.casefold().split())]
                    if not deezer_id and len(matches) != 1:
                        return None
                    for artist in matches[:2]:
                        ident = str(artist.get("id", ""))
                        if not re.fullmatch(r"[a-f0-9-]{36}", ident):
                            continue
                        await asyncio.sleep(max(0, self.downloader.catalog_next_request - time.monotonic()))
                        self.downloader.catalog_next_request = time.monotonic() + 1
                        result = await client.get(
                            f"https://musicbrainz.org/ws/2/artist/{ident}", params={"inc": "url-rels", "fmt": "json"},
                        )
                        resources = [row.get("url", {}).get("resource", "") for row in
                                     result.raise_for_status().json().get("relations", [])]
                        if deezer_id and not any(re.fullmatch(
                            rf"https?://(?:www\.)?deezer\.com/(?:[a-z]{{2}}/)?artist/{deezer_id}/?", url
                        ) for url in resources):
                            continue
                        for url in resources:
                            if re.fullmatch(r"https://open\.spotify\.com/artist/[A-Za-z0-9]{22}/?", url):
                                return url
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            return None
        return None

    @staticmethod
    def track(row: dict, apple: bool = False) -> Choice | None:
        name = row.get("trackName" if apple else "title")
        artist = row.get("artistName") if apple else (row.get("artist") or {}).get("name")
        if not isinstance(artist, str) or not isinstance(name, str) or not artist or not name:
            return None
        value = row.get("trackTimeMillis" if apple else "duration")
        duration = int(value / (1000 if apple else 1)) if isinstance(value, (int, float)) else None
        cover = row.get("artworkUrl100") if apple else (row.get("album") or {}).get("cover_big")
        parsed = urlsplit(cover or "")
        allowed = parsed.scheme == "https" and (
            (parsed.hostname or "").endswith(".mzstatic.com") or
            (parsed.hostname or "").endswith(".dzcdn.net")
        )
        item_id = str(row.get("trackId" if apple else "id", ""))
        if not item_id.isdigit():
            return None
        audio = SpotifyTrack(id="", title=name, artists=artist, duration=duration,
                             cover_url=cover if allowed else None)
        url = f"https://{'music.apple.com' if apple else 'www.deezer.com'}/track/{item_id}"
        return Choice(audio.search_query, Job(Platform.SPOTIFY, url, f"catalog:{url}",
                                              audio=True, spotify=audio))

    async def search(self, query: str, artist: bool = False) -> Catalog:
        if artist:
            records = await self.deezer("search/artist", q=query, limit=12)
            key = " ".join(query.casefold().split())
            artists = [
                item for item in records.get("data", [])
                if isinstance(item, dict) and str(item.get("id", "")).isdigit()
                and all(word in item.get("name", "").casefold() for word in key.split())
            ]
            best = max(artists, key=lambda item: (item["name"].casefold() == key, item.get("nb_fan") or 0),
                       default=None)
            spotify = await self.artist_spotify(best["name"] if best else query, str(best["id"]) if best else None)
            if spotify:
                try:
                    catalog = await self.collection(spotify)
                    if catalog.choices:
                        return catalog
                except DownloadError:
                    pass
            if best:
                collection = await self.collection(f"https://www.deezer.com/artist/{best['id']}")
                if collection.choices:
                    return collection
            rows = await self.itunes(query)
            return Catalog(query, self.dedup(self.track(row, True) for row in rows), False)

        requests = [self.deezer("search/track", q=query, limit=16), self.itunes(query)]
        if "-" in query:
            performer, title = (part.strip().replace('"', '') for part in query.split("-", 1))
            if performer and title:
                requests.insert(0, self.deezer("search/track",
                                               q=f'artist:"{performer}" track:"{title}"', limit=8))
        results = await asyncio.gather(*requests)
        apple = results[-1]
        candidates = [self.track(row) for result in results[:-1] for row in result.get("data", [])
                      if isinstance(row, dict)]
        choices = self.dedup([*candidates, *(self.track(row, True) for row in apple if isinstance(row, dict))])
        if len(choices) < 4:
            try:
                data = await self.downloader.ytdlp.extract(f"scsearch8:{query}", "soundcloud", flat=True)
            except DownloadError:
                data = {}
            choices = self.dedup([*choices, *self.soundcloud_tracks(data)])
        return Catalog(query, choices[:16], False)

    @staticmethod
    def dedup(choices) -> list[Choice]:
        output = {}
        for choice in choices:
            if choice is not None:
                key = re.sub(r"\W+", "", choice.title.casefold())
                output.setdefault(key, choice)
        return list(output.values())

    @staticmethod
    def soundcloud_tracks(info: dict) -> list[Choice]:
        choices = []
        for row in info.get("entries") or []:
            if not row or not isinstance(url := row.get("url"), str):
                continue
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.hostname != "soundcloud.com" or parsed.query:
                continue
            path = parsed.path.strip("/").split("/")
            title = row.get("title") or url
            if len(path) == 2 and path[1] not in {"sets", "tracks", "albums", "likes", "reposts"}:
                key = hashlib.sha256(url.encode()).hexdigest()[:30]
                choices.append(Choice(title, Job(Platform.SOUNDCLOUD, url, f"sc:{key}", audio=True)))
            elif len(path) == 3 and path[1] == "sets":
                choices.append(Choice(title, collection=url))
        return choices

    async def related_artist_albums(self, title: str, tracks: list[Choice]) -> list[Choice]:
        records = await self.deezer("search/artist", q=title, limit=8)
        fingerprints = {
            (c.job.spotify.title.casefold(), c.job.spotify.duration) for c in tracks
            if c.job and c.job.spotify and c.job.spotify.duration
        }
        if not fingerprints:
            return []
        candidates = [
            row for row in records.get("data", []) if isinstance(row, dict)
            and str(row.get("id", "")).isdigit() and row.get("name", "").casefold() == title.casefold()
        ][:4]
        for row in candidates:
            artist_id = row["id"]
            top = await self.deezer(f"artist/{artist_id}/top", limit=15)
            score = sum(any(track.get("title", "").casefold() == name and
                            abs((track.get("duration") or 0) - duration) <= 3
                            for name, duration in fingerprints)
                        for track in top.get("data", []) if isinstance(track, dict))
            if score >= min(len(fingerprints), 2):
                albums = await self.deezer(f"artist/{artist_id}/albums", limit=50)
                return self.album_choices(albums)
        return []

    @staticmethod
    def album_choices(albums: dict) -> list[Choice]:
        return [
            Choice("💿 " + (album.get("title") or "Deezer"),
                   collection=f"https://www.deezer.com/album/{album['id']}")
            for album in albums.get("data", [])
            if isinstance(album, dict) and str(album.get("id", "")).isdigit()
        ]

    async def collection(self, url: str) -> Catalog:
        parsed = urlsplit(url)
        if parts := spotify_parts(url):
            plan = await self.downloader.plan(Platform.SPOTIFY, url, menu=True)
            choices = [Choice(job.spotify.search_query, job) for job in plan.jobs if job.spotify]
            if parts[0] == "artist" and plan.title:
                choices += await self.related_artist_albums(plan.title, choices)
            return Catalog(plan.title or "Spotify", choices, cover=plan.cover)
        if parsed.hostname in {"deezer.com", "www.deezer.com"} and (
            match := re.fullmatch(r"/(?:[a-z]{2}/)?(artist|album|playlist)/([0-9]+)/?", parsed.path)
        ):
            kind, item_id = match.groups()
            title_info = await self.deezer(f"{kind}/{item_id}")
            if kind == "artist":
                rows = await self.deezer(f"artist/{item_id}/top", limit=20)
                albums = await self.deezer(f"artist/{item_id}/albums", limit=50)
                choices = self.dedup(self.track(row) for row in rows.get("data", [])
                                     if isinstance(row, dict))
                choices.extend(self.album_choices(albums))
            else:
                rows = await self.deezer(f"{kind}/{item_id}/tracks", limit=100)
                choices = self.dedup(self.track(row) for row in rows.get("data", [])
                                     if isinstance(row, dict))
            return Catalog(title_info.get("name") or title_info.get("title") or "Deezer", choices,
                           cover=title_info.get("picture_big") or title_info.get("cover_big"))
        if parsed.hostname in {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}:
            source = url.rstrip("/")
            if len(parsed.path.strip("/").split("/")) == 1:
                source += "/tracks"
            categories = [Choice(label, collection=url.rstrip("/") + "/" + segment)
                          for segment, label in (("albums", "💿 آلبوم‌ها"), ("sets", "📻 پلی‌لیست‌ها"),
                                                 ("likes", "❤️ پسندها"), ("reposts", "🔁 بازنشرها"))] \
                if len(parsed.path.strip("/").split("/")) == 1 else []
            info = await self.downloader.ytdlp.extract(source, "soundcloud", flat=True, limit=100)
            return Catalog(info.get("title") or "SoundCloud", categories + self.soundcloud_tracks(info),
                           cover=info.get("thumbnail"))
        raise DownloadError("err_unsupported_link")


def is_music_collection(platform: Platform, url: str) -> bool:
    if platform is Platform.SPOTIFY:
        parts = spotify_parts(url)
        return bool(parts and parts[0] != "track")
    if platform is Platform.DEEZER:
        return True
    if platform is Platform.SOUNDCLOUD:
        segments = urlsplit(url).path.strip("/").split("/")
        return len(segments) == 1 or segments[1] in {"sets", "tracks", "albums", "likes", "reposts"}
    return False
