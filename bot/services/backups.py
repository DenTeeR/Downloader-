"""Signed, bot-bound SQLite snapshots and offline restoration."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from ..config import Config, load_config

MAX_ARCHIVE = 20 * 1024 * 1024
MAX_DATABASE = 256 * 1024 * 1024
TABLES = {"users", "downloads", "settings", "cache"}
EXCLUDED_STATE = ("galleries", "shares", "timed_deletes")


class BackupError(ValueError):
    pass


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _manifest(config: Config, database: Path) -> dict:
    digest = _digest(database)
    bot_id = config.bot_token.split(":", 1)[0]
    signature = hmac.new(config.bot_token.encode(), f"downloader-v1:{bot_id}:{digest}".encode(),
                         hashlib.sha256).hexdigest()
    return {"version": 1, "bot": bot_id, "digest": digest, "signature": signature}


def create_backup(config: Config, directory: Path) -> Path:
    snapshot = directory / "database.sqlite"
    with closing(sqlite3.connect(config.database_path)) as source, closing(sqlite3.connect(snapshot)) as copy:
        source.backup(copy, pages=256)
        tables = {row[0] for row in copy.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        for table in EXCLUDED_STATE:
            if table in tables:
                copy.execute(f"DELETE FROM {table}")
        copy.execute("DELETE FROM settings WHERE key LIKE 'backup:%'")
        if "subscriptions" in tables:
            copy.execute("UPDATE subscriptions SET seen='', next_check=0")
        copy.commit()
        copy.execute("VACUUM")
    if snapshot.stat().st_size > MAX_DATABASE:
        raise BackupError("دیتابیس برای بکاپ تلگرامی بزرگ است.")
    archive_path = directory / "downloader-backup.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(_manifest(config, snapshot)))
        archive.write(snapshot, "database.sqlite")
    if archive_path.stat().st_size > MAX_ARCHIVE:
        raise BackupError("حجم بکاپ بیشتر از بیست مگابایت است.")
    return archive_path


def validate_backup(config: Config, archive_path: Path, snapshot: Path) -> None:
    try:
        if archive_path.stat().st_size > MAX_ARCHIVE:
            raise BackupError("حجم بکاپ بیشتر از بیست مگابایت است.")
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
            if sorted(names) != ["database.sqlite", "manifest.json"]:
                raise BackupError("ساختار فایل بکاپ معتبر نیست.")
            if archive.getinfo("manifest.json").file_size > 2048 or (
                archive.getinfo("database.sqlite").file_size > MAX_DATABASE
            ):
                raise BackupError("حجم فایل‌های داخل بکاپ معتبر نیست.")
            manifest = json.loads(archive.read("manifest.json"))
            with archive.open("database.sqlite") as source, snapshot.open("wb") as output:
                while chunk := source.read(65536):
                    output.write(chunk)
                    if output.tell() > MAX_DATABASE:
                        raise BackupError("دیتابیس از سقف حجم عبور کرد.")
        expected = _manifest(config, snapshot)
        if not isinstance(manifest, dict) or any(
            manifest.get(field) != expected[field] for field in ("version", "bot", "digest")
        ) or not (
            isinstance(manifest.get("signature"), str) and
            hmac.compare_digest(manifest["signature"], expected["signature"])
        ):
            raise BackupError("امضای بکاپ با این ربات مطابقت ندارد.")
        with closing(sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            schema = list(source.execute("SELECT name, type, sql FROM sqlite_schema"))
            if not TABLES.issubset(name for name, kind, _ in schema if kind == "table") or any(
                kind in {"trigger", "view"} or (sql or "").upper().startswith("CREATE VIRTUAL")
                for _, kind, sql in schema
            ) or source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise BackupError("دیتابیس بکاپ معتبر نیست.")
    except (OSError, RuntimeError, sqlite3.Error, zipfile.BadZipFile, ValueError) as exc:
        if isinstance(exc, BackupError):
            raise
        raise BackupError("فایل بکاپ قابل خواندن نیست.") from exc


def restore(config: Config, archive: Path) -> Path:
    """Validate first, then restore an offline database and keep a recovery copy."""
    config.database_path.parent.mkdir(parents=True, exist_ok=True)
    with config.database_path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("برای بازیابی ابتدا سرویس ربات را متوقف کنید.") from exc
        return _restore_locked(config, archive)


def _restore_locked(config: Config, archive: Path) -> Path:
    with tempfile.TemporaryDirectory(dir=config.database_path.parent) as tmp:
        snapshot = Path(tmp) / "restore.sqlite"
        validate_backup(config, archive, snapshot)
        fd, filename = tempfile.mkstemp(prefix="before-restore-", suffix=".sqlite",
                                        dir=config.database_path.parent)
        os.close(fd)
        previous = Path(filename)
        with closing(sqlite3.connect(config.database_path, timeout=1)) as target, closing(
            sqlite3.connect(previous)
        ) as copy, closing(sqlite3.connect(snapshot)) as source:
            target.backup(copy)
            source.backup(target)
            target.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return previous


def main() -> None:
    parser = argparse.ArgumentParser(description="Restore a signed backup while the bot is offline.")
    parser.add_argument("archive", type=Path)
    parser.add_argument("--offline", required=True, action="store_true")
    args = parser.parse_args()
    try:
        print(restore(load_config(), args.archive))
    except (BackupError, OSError, sqlite3.Error) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
