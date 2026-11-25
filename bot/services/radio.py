"""Bounded audio queues and a continuous FFmpeg output to Telegram RTMP."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .downloader import Downloader, Job
from .media import DownloadError

SAMPLE_BYTES = 48_000 * 2 * 2
FRAME_SECONDS = 0.1
FRAME_SIZE = int(SAMPLE_BYTES * FRAME_SECONDS)


def valid_target(address: str) -> bool:
    if not isinstance(address, str):
        return False
    try:
        url = urlsplit(address)
    except ValueError:
        return False
    host = url.hostname or ""
    return (url.scheme == "rtmps" and host.endswith(".rtmp.t.me") and not url.username
            and not url.password and bool(url.path.strip("/")))


@dataclass
class Station:
    queue: deque[Job] = field(default_factory=lambda: deque(maxlen=100))
    current: Job | None = None
    task: asyncio.Task | None = None
    paused: bool = False
    skip: bool = False
    error: bool = False
    seconds: float = 0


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
    def __init__(self, targets: dict[int, str], downloader: Downloader) -> None:
        self.targets = {chat: url for chat, url in targets.items() if valid_target(url)}
        self.stations = {chat: Station() for chat in self.targets}
        self.downloader = downloader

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
            return (await self.downloader.run(job, directory))[0].path

    async def stream(self, target: str, station: Station) -> None:
        output = decoder = None
        pending: asyncio.Task | None = None
        directory = self.downloader.new_workdir()
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        last_work = next_tick
        try:
            output = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "pipe:0",
                "-f", "lavfi", "-i", "color=c=0x202735:s=640x360:r=10",
                "-map", "1:v:0", "-map", "0:a:0", "-c:v", "libx264", "-preset", "ultrafast",
                "-tune", "zerolatency", "-pix_fmt", "yuv420p", "-g", "20", "-threads", "2",
                "-c:a", "aac", "-b:a", "128k", "-f", "flv", target,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert output.stdin is not None
            while True:
                if station.skip or station.seconds >= 1200:
                    station.skip = False
                    station.seconds = 0
                    if pending:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                        pending = None
                    await _terminate(decoder)
                    decoder = None
                    station.current = None

                if station.current is None and station.queue:
                    station.current = station.queue.popleft()
                    station.seconds = 0
                    track_dir = directory / "track"
                    self.downloader.cleanup(track_dir)
                    track_dir.mkdir()
                    pending = asyncio.create_task(self.prepare(station.current, track_dir))

                if pending and pending.done():
                    try:
                        path = pending.result()
                    except DownloadError:
                        station.current = None
                    else:
                        decoder = await asyncio.create_subprocess_exec(
                            "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
                            "-vn", "-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1",
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                        )
                    pending = None

                frame = bytes(FRAME_SIZE)
                if decoder and decoder.stdout and not station.paused:
                    try:
                        frame = await asyncio.wait_for(decoder.stdout.readexactly(FRAME_SIZE), 2)
                        station.seconds += FRAME_SECONDS
                    except asyncio.IncompleteReadError as exc:
                        frame = exc.partial.ljust(FRAME_SIZE, b"\0")
                        await _terminate(decoder)
                        decoder = None
                        station.current = None
                if station.current or station.queue:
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
                if pending:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                await _terminate(decoder)
                await _terminate(output)
            finally:
                if station.current:
                    station.queue.appendleft(station.current)
                station.current = None
                self.downloader.cleanup(directory)
