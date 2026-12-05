"""SQLite storage: users, download log, and a file_id cache."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .config import Config

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    joined_at   INTEGER NOT NULL,
    last_seen   INTEGER NOT NULL,
    is_banned   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS downloads (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    platform    TEXT NOT NULL,
    url         TEXT NOT NULL,
    success     INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at);
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS administrators (
    user_id     INTEGER PRIMARY KEY,
    granted_by  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS private_users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner       INTEGER NOT NULL,
    chat        INTEGER NOT NULL,
    thread      INTEGER NOT NULL DEFAULT 0,
    service     TEXT NOT NULL,
    account     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    paused      INTEGER NOT NULL DEFAULT 0,
    seen        TEXT NOT NULL DEFAULT '',
    next_check  INTEGER NOT NULL DEFAULT 0,
    revision    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (owner,chat,thread,service,account)
);
CREATE TABLE IF NOT EXISTS download_queue (
    id          INTEGER PRIMARY KEY,
    lane        TEXT NOT NULL,
    owner       INTEGER NOT NULL UNIQUE,
    chat        INTEGER NOT NULL,
    message     INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    created     INTEGER NOT NULL,
    state       TEXT NOT NULL DEFAULT 'queued'
);
CREATE TABLE IF NOT EXISTS quality_menus (
    token       TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    expires     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS recent_errors (
    id          INTEGER PRIMARY KEY,
    platform    TEXT NOT NULL,
    reason      TEXT NOT NULL,
    created     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS timings (
    id          INTEGER PRIMARY KEY,
    platform    TEXT NOT NULL,
    bytes       INTEGER NOT NULL,
    prep        REAL NOT NULL,
    upload      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS timed_deletes (
    chat        INTEGER NOT NULL,
    message     INTEGER NOT NULL,
    expires     REAL NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    bot_id      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat, message)
);
CREATE TABLE IF NOT EXISTS adult_handoffs (
    token       TEXT PRIMARY KEY,
    owner       INTEGER NOT NULL,
    chat        INTEGER NOT NULL,
    message     INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    expires     REAL NOT NULL,
    state       TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS shares (
    token       TEXT PRIMARY KEY,
    file_id     TEXT NOT NULL,
    expires     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS galleries (
    token       TEXT PRIMARY KEY,
    state       TEXT NOT NULL,
    expires     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cache (
    key         TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
"""


def _today_start() -> int:
    now = time.localtime()
    return int(time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1)))


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.executescript(SCHEMA)
        for table, field in (("subscriptions", "revision"), ("timed_deletes", "bot_id")):
            async with self._db.execute(f"PRAGMA table_info({table})") as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            if field not in columns:
                await self._db.execute(f"ALTER TABLE {table} ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0")
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()

    @property
    def db(self) -> aiosqlite.Connection:
        assert self._db is not None, "Database.connect() was not called"
        return self._db

    # ---- users -------------------------------------------------------------

    async def touch_user(self, user_id: int, username: str | None, first_name: str | None) -> None:
        now = int(time.time())
        await self.db.execute(
            """INSERT INTO users (id, username, first_name, joined_at, last_seen)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 username=excluded.username, first_name=excluded.first_name,
                 last_seen=excluded.last_seen""",
            (user_id, username, first_name, now, now),
        )
        await self.db.commit()

    async def is_banned(self, user_id: int) -> bool:
        async with self.db.execute("SELECT is_banned FROM users WHERE id=?", (user_id,)) as cur:
            row = await cur.fetchone()
        return bool(row and row[0])

    async def set_banned(self, user_id: int, banned: bool) -> bool:
        cur = await self.db.execute(
            "UPDATE users SET is_banned=? WHERE id=?", (int(banned), user_id)
        )
        await self.db.commit()
        return cur.rowcount > 0

    async def all_user_ids(self) -> list[int]:
        async with self.db.execute("SELECT id FROM users WHERE is_banned=0") as cur:
            return [row[0] for row in await cur.fetchall()]

    # ---- downloads ---------------------------------------------------------

    async def log_download(self, user_id: int, platform: str, url: str, success: bool) -> None:
        await self.db.execute(
            "INSERT INTO downloads (user_id, platform, url, success, created_at) VALUES (?,?,?,?,?)",
            (user_id, platform, url, int(success), int(time.time())),
        )
        await self.db.commit()

    async def stats(self) -> dict[str, Any]:
        today = _today_start()

        async def scalar(sql: str, *args: Any) -> int:
            async with self.db.execute(sql, args) as cur:
                row = await cur.fetchone()
            return int(row[0] or 0) if row else 0

        async with self.db.execute(
            "SELECT platform, COUNT(*) FROM downloads WHERE success=1 GROUP BY platform "
            "ORDER BY COUNT(*) DESC"
        ) as cur:
            per_platform = [(row[0], row[1]) for row in await cur.fetchall()]

        return {
            "users": await scalar("SELECT COUNT(*) FROM users"),
            "users_today": await scalar("SELECT COUNT(*) FROM users WHERE joined_at>=?", today),
            "active_today": await scalar("SELECT COUNT(*) FROM users WHERE last_seen>=?", today),
            "banned": await scalar("SELECT COUNT(*) FROM users WHERE is_banned=1"),
            "downloads": await scalar("SELECT COUNT(*) FROM downloads WHERE success=1"),
            "downloads_today": await scalar(
                "SELECT COUNT(*) FROM downloads WHERE success=1 AND created_at>=?", today
            ),
            "failed": await scalar("SELECT COUNT(*) FROM downloads WHERE success=0"),
            "per_platform": per_platform,
        }

    # ---- file_id cache -----------------------------------------------------

    async def cache_get(self, key: str) -> dict[str, Any] | None:
        async with self.db.execute("SELECT payload FROM cache WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
        return json.loads(row[0]) if row else None

    async def cache_set(self, key: str, payload: dict[str, Any]) -> None:
        await self.db.execute(
            "INSERT OR REPLACE INTO cache (key, payload, created_at) VALUES (?, ?, ?)",
            (key, json.dumps(payload, ensure_ascii=False), int(time.time())),
        )
        await self.db.commit()

    async def cache_delete(self, key: str) -> None:
        await self.db.execute("DELETE FROM cache WHERE key=?", (key,))
        await self.db.commit()

    # ---- settings (design, ...) ---------------------------------------------

    async def get_setting(self, key: str) -> str | None:
        async with self.db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def set_setting(self, key: str, value: str) -> None:
        await self.db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value)
        )
        await self.db.commit()

    async def save_quality_menu(self, token: str, payload: dict) -> None:
        await self.db.execute("INSERT OR REPLACE INTO quality_menus VALUES (?, ?, ?)",
                              (token, json.dumps(payload), time.time() + 3600))
        await self.db.commit()

    async def load_quality_menu(self, token: str) -> dict | None:
        async with self.db.execute("SELECT payload FROM quality_menus WHERE token=? AND expires>?",
                                   (token, time.time())) as cursor:
            row = await cursor.fetchone()
        return json.loads(row[0]) if row else None

    async def delete_quality_menu(self, token: str) -> None:
        await self.db.execute("DELETE FROM quality_menus WHERE token=?", (token,))
        await self.db.commit()

    async def gallery_set(self, token: str, state: dict, expires: float) -> None:
        await self.db.execute("INSERT OR REPLACE INTO galleries VALUES (?, ?, ?)",
                              (token, json.dumps(state, ensure_ascii=False), expires))
        await self.db.commit()

    async def gallery_get(self, token: str) -> tuple[dict, float] | None:
        async with self.db.execute("SELECT state, expires FROM galleries WHERE token=?",
                                   (token,)) as cursor:
            row = await cursor.fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    async def prune_galleries(self, now: float) -> list[str]:
        async with self.db.execute("DELETE FROM galleries WHERE expires <= ? RETURNING token",
                                   (now,)) as cursor:
            tokens = [row[0] for row in await cursor.fetchall()]
        await self.db.commit()
        return tokens

    async def admin_ids(self, config: Config) -> set[int]:
        async with self.db.execute("SELECT user_id, granted_by FROM administrators") as cursor:
            pending = dict(await cursor.fetchall())
        allowed = set(config.admin_ids)
        while pending:
            new = {user_id for user_id, source in pending.items() if source in allowed}
            if not new:
                break
            allowed.update(new)
            for user_id in new:
                del pending[user_id]
        return allowed

    async def is_admin(self, user_id: int, config: Config) -> bool:
        return user_id in config.admin_ids or user_id in await self.admin_ids(config)

    async def remember_private_user(self, user_id: int, username: str) -> None:
        await self.db.execute("INSERT OR REPLACE INTO private_users VALUES (?, ?)",
                              (user_id, username.casefold()))
        await self.db.commit()

    async def private_users_for(self, username: str) -> list[int]:
        async with self.db.execute("SELECT user_id FROM private_users WHERE username=? LIMIT 10",
                                   (username.casefold(),)) as cursor:
            return [row[0] for row in await cursor.fetchall()]

    async def grant_admin(self, user_id: int, granted_by: int) -> None:
        await self.db.execute("INSERT OR REPLACE INTO administrators VALUES (?, ?)", (user_id, granted_by))
        await self.db.commit()

    async def revoke_admin(self, user_id: int) -> None:
        await self.db.execute("DELETE FROM administrators WHERE user_id=?", (user_id,))
        await self.db.commit()

    async def service_stats(self, days: int) -> list:
        cutoff = int(time.time()) - days * 86400
        async with self.db.execute(
            "SELECT platform, SUM(success), COUNT(*) FROM downloads WHERE created_at>=? "
            "GROUP BY platform ORDER BY COUNT(*) DESC", (cutoff,),
        ) as cur:
            return await cur.fetchall()

    async def active_since(self, days: int) -> int:
        async with self.db.execute("SELECT COUNT(*) FROM users WHERE last_seen>=?",
                                   (int(time.time()) - days * 86400,)) as cur:
            row = await cur.fetchone()
        return row[0]

    async def has_pending_download(self, owner: int) -> bool:
        async with self.db.execute("SELECT 1 FROM download_queue WHERE owner=?", (owner,)) as cur:
            return await cur.fetchone() is not None

    async def queue_counts(self) -> dict[str, int]:
        async with self.db.execute("SELECT state, COUNT(*) FROM download_queue GROUP BY state") as cur:
            return dict(await cur.fetchall())

    async def record_error(self, platform: str, reason: str) -> None:
        await self.db.execute("INSERT INTO recent_errors (platform,reason,created) VALUES (?,?,?)",
                              (platform, reason, int(time.time())))
        await self.db.execute("DELETE FROM recent_errors WHERE id NOT IN "
                              "(SELECT id FROM recent_errors ORDER BY id DESC LIMIT 20)")
        await self.db.commit()

    async def recent_errors(self) -> list:
        async with self.db.execute(
            "SELECT platform,reason,created FROM recent_errors ORDER BY id DESC LIMIT 10"
        ) as cur:
            return await cur.fetchall()

    async def revoke_admin_tree(self, user_id: int) -> int:
        async with self.db.execute(
            """DELETE FROM administrators WHERE user_id IN (
                 WITH RECURSIVE descendants(id) AS (
                   SELECT ? UNION SELECT a.user_id FROM administrators a
                   JOIN descendants d ON a.granted_by=d.id
                 ) SELECT id FROM descendants
               ) RETURNING user_id""", (user_id,),
        ) as cur:
            removed = len(await cur.fetchall())
        await self.db.commit()
        return removed

    async def record_speed(self, platform: str, size: int, preparation: float, upload: float) -> None:
        if size < 512 * 1024:
            return
        await self.db.execute("INSERT INTO timings (platform, bytes, prep, upload) VALUES (?,?,?,?)",
                              (platform, size, preparation, upload))
        await self.db.execute(
            "DELETE FROM timings WHERE platform=? AND id NOT IN "
            "(SELECT id FROM timings WHERE platform=? ORDER BY id DESC LIMIT 10)", (platform, platform)
        )
        await self.db.commit()

    async def speed_samples(self, platform: str | None = None) -> list:
        async with self.db.execute(
            "SELECT platform, bytes, prep, upload FROM timings WHERE (? IS NULL OR platform=?) "
            "ORDER BY id DESC LIMIT ?", (platform, platform, 25 if platform is None else 10)
        ) as cursor:
            return await cursor.fetchall()

    async def save_share(self, token: str, file_id: str, expires: float) -> None:
        await self.db.execute("INSERT INTO shares VALUES (?, ?, ?)", (token, file_id, expires))
        await self.db.commit()

    async def read_share(self, token: str, now: float) -> str | None:
        if len(token) != 16:
            return None
        async with self.db.execute("SELECT file_id FROM shares WHERE token=? AND expires>?",
                                   (token, now)) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None

    async def prune_shares(self, now: float) -> None:
        await self.db.execute("DELETE FROM shares WHERE expires<=?", (now,))
        await self.db.commit()

    async def schedule_delete(self, chat: int, message: int, expires: float, bot_id: int = 0) -> None:
        await self.db.execute("INSERT OR IGNORE INTO timed_deletes (chat,message,expires,bot_id) VALUES (?, ?, ?, ?)",
                              (chat, message, expires, bot_id))
        await self.db.commit()
