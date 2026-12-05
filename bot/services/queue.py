"""SQLite-backed admission and claiming for Telegram download requests."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite

from ..database import Database

log = logging.getLogger(__name__)


class DownloadQueue:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.changed = asyncio.Event()
        self._lock = asyncio.Lock()

    async def enqueue(self, lane: str, owner: int, chat: int, message: int, payload: dict) -> str:
        # Keep the capacity check and insert in one statement.
        async with self._lock:
            cursor = await self.db.db.execute(
                """INSERT INTO download_queue(lane,owner,chat,message,payload,created)
                   SELECT ?,?,?,?,?,? WHERE
                   NOT EXISTS(SELECT 1 FROM download_queue WHERE owner=?)
                   AND (SELECT COUNT(*) FROM download_queue)<20""",
                (lane, owner, chat, message, json.dumps({**payload, "created": int(time.time())}), int(time.time()), owner),
            )
            if cursor.rowcount == 0:
                async with self.db.db.execute("SELECT 1 FROM download_queue WHERE owner=?", (owner,)) as cur:
                    return "busy" if await cur.fetchone() else "queue_full"
            await self.db.db.commit()
        self.changed.set()
        return "queued"

    async def recover(self) -> list[tuple[int, int, dict]]:
        async with self.db.db.execute(
            "SELECT chat,message,payload FROM download_queue WHERE state='running'"
        ) as cur:
            interrupted = [(chat, message, json.loads(payload)) for chat, message, payload in await cur.fetchall()]
        await self.db.db.execute("DELETE FROM download_queue WHERE state='running'")
        await self.db.db.commit()
        return interrupted

    async def claim(self, lane: str) -> tuple | None:
        async with self._lock:
            async with self.db.db.execute(
                """SELECT id,owner,chat,message,payload FROM download_queue
                   WHERE lane=? AND state='queued' ORDER BY id LIMIT 1""", (lane,),
            ) as cur:
                row = await cur.fetchone()
            if row:
                await self.db.db.execute("UPDATE download_queue SET state='running' WHERE id=?", (row[0],))
                await self.db.db.commit()
            return row

    async def work(self, lane: str, dispatch: Callable[..., Awaitable[Any]]) -> None:
        while True:
            self.changed.clear()
            row = await self.claim(lane)
            if row is None:
                try:
                    await asyncio.wait_for(self.changed.wait(), 1)
                except TimeoutError:
                    pass
                continue
            ticket, owner, chat, message, payload = row
            try:
                await dispatch(owner, chat, message, json.loads(payload))
            except asyncio.CancelledError:
                # The next startup reports interrupted sends without replaying them.
                raise
            except Exception:
                log.exception("Download queue request %d failed", ticket)
            await self.db.db.execute("DELETE FROM download_queue WHERE id=?", (ticket,))
            await self.db.db.commit()
