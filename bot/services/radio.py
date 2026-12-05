"""Bounded audio queues and a continuous FFmpeg output to Telegram RTMP."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import uuid
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Callable
from pathlib import Path
from urllib.parse import urlsplit

from .downloader import Downloader, Job
from .media import DownloadError, _run
from .job_payload import decode_job, encode_job
from .updates import write_json

SAMPLE_BYTES = 48_000 * 2 * 2
FRAME_SECONDS = 0.1
FRAME_SIZE = int(SAMPLE_BYTES * FRAME_SECONDS)
MODES = ("normal", "repeat_all", "repeat_one", "shuffle")
LIMIT = 100


def valid_target(address: str) -> bool:
    if not isinstance(address, str):
        return False
    try:
        url = urlsplit(address)
        return bool(url.scheme == "rtmps" and (url.hostname or "").endswith(".rtmp.t.me")
                    and re.fullmatch(r"[a-z0-9.]+(?::443)?", url.netloc)
                    and re.fullmatch(r"/[A-Za-z0-9_=-]+(?:/[A-Za-z0-9_=-]+)*/?", url.path)
                    and not url.query and not url.fragment)
    except ValueError:
        return False


@dataclass
class Station:
    queue: deque[Job] = field(default_factory=lambda: deque(maxlen=LIMIT))
    current: Job | None = None
    task: asyncio.Task | None = None
    paused: bool = False
    skip: bool = False
    error: bool = False
    seconds: float = 0
    mode: str = "normal"
    live: bool = False
    history: deque[Job] = field(default_factory=lambda: deque(maxlen=20))
    on_change: Callable[[], None] = field(default=lambda: None, repr=False)
    artwork: bytes | None = field(default=None, repr=False)
    next_job: Job | None = None

    def advance(self, *, completed: bool) -> None:
        if self.current:
            if completed and self.mode == "repeat_one":
                self.next_job = self.current
            else:
                self.history.append(self.current)
                if self.mode == "repeat_all" and len(self.queue) < LIMIT:
                    self.queue.append(self.current)
        self.current = None
        self.on_change()

    def take_next(self) -> Job | None:
        if self.next_job:
            next_job, self.next_job = self.next_job, None
            return next_job
        if not self.queue:
            return None
        if self.mode == "shuffle":
            index = random.randrange(len(self.queue))
            track = self.queue[index]
            del self.queue[index]
            return track
        return self.queue.popleft()


@dataclass
class Preparation:
    job: Job
    directory: Path
    task: asyncio.Task[Path]

    async def close(self) -> None:
        if not self.task.done():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def _terminate(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None:
        return
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.communicate(), 3)
        except TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            await asyncio.wait_for(proc.communicate(), 3)


class Radio:
    def __init__(self, targets: dict[int, str], downloader: Downloader, *, persistent: bool = False) -> None:
        self.targets = {chat: url for chat, url in targets.items() if valid_target(url)}
        self.downloader = downloader
        self.directory = downloader.config.database_path.parent / "radio" if persistent else None
        self.stations: dict[int, Station] = {}
        self.seen: set[int] = set()
        if self.directory:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            for path in sorted(self.directory.glob("key-*.json"))[:6]:
                try:
                    data = json.loads(path.read_text())
                    chat = int(path.stem.removeprefix("key-"))
                    if valid_target(data.get("address", "")):
                        self.targets[chat] = data["address"]
                except (OSError, ValueError, AttributeError):
                    continue
        for chat in self.targets:
            self.stations[chat] = self.load_station(chat)

    def load_station(self, chat: int) -> Station:
        station = Station()
        if self.directory:
            path = self.directory / f"queue-{chat}.json"
            try:
                if path.stat().st_size <= 1024 * 1024:
                    data = json.loads(path.read_text())
                    station.queue.extend(decode_job(job) for job in data["queue"][:LIMIT])
                    if data.get("mode") in MODES:
                        station.mode = data["mode"]
            except (OSError, ValueError, KeyError, TypeError):
                station.queue.clear()
            station.on_change = lambda: self.save(chat, station)
        return station

    def save(self, chat: int, station: Station) -> None:
        if self.directory:
            jobs = [job for job in (station.next_job, station.current) if job is not None] + list(station.queue)
            write_json(self.directory / f"queue-{chat}.json", {
                "mode": station.mode, "queue": [encode_job(job) for job in jobs[:LIMIT]],
            })

    def configure(self, chat: int, address: str) -> None:
        if not valid_target(address) or self.directory is None:
            raise ValueError("invalid RTMPS address")
        if chat not in self.targets and len(self.targets) >= 6:
            raise ValueError("station limit")
        write_json(self.directory / f"key-{chat}.json", {"address": address})
        self.targets[chat] = address
        if chat not in self.stations:
            self.stations[chat] = self.load_station(chat)
            self.stations[chat].live = chat in self.seen

    def add(self, chat: int, jobs: list[Job]) -> bool:
        station = self.stations[chat]
        if len(jobs) + len(station.queue) + bool(station.current) + bool(station.next_job) > LIMIT:
            return False
        station.queue.extend(jobs)
        station.on_change()
        if station.live:
            self.start(chat)
        return True

    async def set_live(self, chat: int, live: bool) -> None:
        if live:
            self.seen.add(chat)
        else:
            self.seen.discard(chat)
        if station := self.stations.get(chat):
            station.live = live
            if live and station.queue:
                self.start(chat)
            elif not live:
                await self.stop(chat)

    def start(self, chat: int) -> None:
        station = self.stations[chat]
        if station.task is None or station.task.done():
            station.error = False
            station.paused = station.skip = False
            station.task = asyncio.create_task(self.stream(self.targets[chat], station))

    async def stop(self, chat: int) -> None:
        station = self.stations.get(chat)
        if station and station.task:
            station.task.cancel()
            with suppress(asyncio.CancelledError):
                await station.task
            station.task = None

    async def close(self) -> None:
        await asyncio.gather(*(self.stop(chat) for chat in self.stations))

    async def prepare(self, job: Job, directory: Path) -> Path:
        async with self.downloader.semaphore:
            media = (await self.downloader.run(job, directory))[0]
        if media.thumbnail and media.thumbnail.is_file():
            artwork = directory / "radio-artwork.jpg"
            if media.thumbnail != artwork:
                artwork.write_bytes(media.thumbnail.read_bytes())
        return media.path

    async def cover_feeder(self, writer: asyncio.StreamWriter, station: Station, fallback: bytes) -> None:
        clock = asyncio.get_running_loop()
        tick = clock.time()
        try:
            while True:
                writer.write(station.artwork or fallback)
                await writer.drain()
                tick = max(tick + FRAME_SECONDS, clock.time() - .2)
                await asyncio.sleep(max(0, tick - clock.time()))
        except (BrokenPipeError, ConnectionResetError):
            pass

    async def stream(self, target: str, station: Station) -> None:
        output = decoder = None
        cover_task = None
        cover_writer = None
        active: Preparation | None = None
        next_track: Preparation | None = None
        try:
            directory = self.downloader.new_workdir()
        except (DownloadError, OSError):
            station.error = True
            return
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        last_work = next_tick

        def schedule(job: Job) -> Preparation:
            path = directory / uuid.uuid4().hex
            path.mkdir()
            return Preparation(job, path, asyncio.create_task(self.prepare(job, path)))

        async def dispose(preparation: Preparation | None) -> None:
            if preparation:
                await preparation.close()
                self.downloader.cleanup(preparation.directory)

        try:
            code, background, _ = await _run(
                "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x202735:s=640x360",
                "-frames:v", "1", "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1", timeout=10,
            )
            if code or not background:
                raise DownloadError("radio_error")
            image_input, image_output = os.pipe()
            try:
                output = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-thread_queue_size", "64", "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "pipe:0",
                    "-thread_queue_size", "32", "-f", "image2pipe", "-framerate", "10",
                    "-vcodec", "mjpeg", "-probesize", "32768", "-i", f"pipe:{image_input}",
                    "-map", "1:v:0", "-map", "0:a:0", "-vf",
                    "scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                    "-pix_fmt", "yuv420p", "-g", "20", "-threads", "2",
                    "-c:a", "aac", "-b:a", "128k", "-f", "flv", target,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL, pass_fds=(image_input,),
                )
            except BaseException:
                os.close(image_output)
                raise
            finally:
                os.close(image_input)
            image_pipe = os.fdopen(image_output, "wb", buffering=0)
            try:
                transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, image_pipe)
            except BaseException:
                image_pipe.close()
                raise
            cover_writer = asyncio.StreamWriter(transport, protocol, None, loop)
            cover_task = asyncio.create_task(self.cover_feeder(cover_writer, station, background))
            assert output.stdin is not None
            while True:
                if station.skip or station.seconds >= 1200:
                    station.skip = False
                    station.seconds = 0
                    await _terminate(decoder)
                    decoder = None
                    await dispose(active)
                    active = None
                    station.artwork = None
                    station.advance(completed=False)

                if station.current is None and (station.queue or station.next_job):
                    station.current = station.take_next()
                    station.on_change()
                    station.seconds = 0
                    if next_track and next_track.job == station.current:
                        active, next_track = next_track, None
                    else:
                        active = schedule(station.current)

                if active and not decoder and active.task.done():
                    try:
                        path = active.task.result()
                    except (DownloadError, OSError):
                        await dispose(active)
                        active = None
                        station.current = None
                        station.on_change()
                    else:
                        cover = active.directory / "radio-artwork.jpg"
                        station.artwork = cover.read_bytes() if cover.is_file() and cover.stat().st_size <= 1024**2 else None
                        decoder = await asyncio.create_subprocess_exec(
                            "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
                            "-vn", "-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1",
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                        )
                upcoming = station.next_job
                if upcoming is None and station.mode != "shuffle" and station.queue:
                    upcoming = station.queue[0]
                if next_track and (not upcoming or next_track.job != upcoming):
                    await dispose(next_track)
                    next_track = None
                if upcoming and not next_track and active:
                    next_track = schedule(upcoming)

                frame = bytes(FRAME_SIZE)
                if decoder and decoder.stdout and not station.paused:
                    try:
                        frame = await asyncio.wait_for(decoder.stdout.readexactly(FRAME_SIZE), 2)
                        station.seconds += FRAME_SECONDS
                    except asyncio.IncompleteReadError as exc:
                        frame = exc.partial.ljust(FRAME_SIZE, b"\0")
                        await _terminate(decoder)
                        decoder = None
                        await dispose(active)
                        active = None
                        station.artwork = None
                        station.advance(completed=True)
                if station.current or station.queue or station.next_job:
                    last_work = loop.time()
                elif loop.time() - last_work >= 60:
                    return
                if output.returncode is not None:
                    raise BrokenPipeError()
                output.stdin.write(frame)
                await asyncio.wait_for(output.stdin.drain(), 10)
                next_tick = max(next_tick + FRAME_SECONDS, loop.time() - 0.3)
                await asyncio.sleep(max(0.0, next_tick - loop.time()))
        except (ConnectionError, TimeoutError, OSError, DownloadError):
            station.error = True
        finally:
            try:
                if cover_task:
                    cover_task.cancel()
                    await asyncio.gather(cover_task, return_exceptions=True)
                if cover_writer:
                    cover_writer.close()
                await _terminate(decoder)
                await _terminate(output)
                await dispose(active)
                await dispose(next_track)
            finally:
                for job in (station.current, station.next_job):
                    if job:
                        station.queue.appendleft(job)
                station.current = station.next_job = None
                station.artwork = None
                station.on_change()
                self.downloader.cleanup(directory)
