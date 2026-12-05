"""Signed, bot-bound SQLite snapshots and offline restoration."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from ..config import Config, load_config
from .cookies import MAX_COOKIE_BYTES, SITE
from .updates import write_json

MAX_ARCHIVE = 20 * 1024 * 1024
MAX_DATABASE = 256 * 1024 * 1024
TABLES = {"users", "downloads", "settings", "cache"}
EXCLUDED_STATE = ("galleries", "shares", "timed_deletes", "download_queue", "quality_menus", "radio_queue", "adult_handoffs")
KEY = "backup-signing.key"
MAX_MEMBERS = 160


class BackupError(ValueError):
    pass


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _legacy_manifest(config: Config, database: Path) -> dict:
    digest = _digest(database)
    bot_id = config.bot_token.split(":", 1)[0]
    signature = hmac.new(config.bot_token.encode(), f"downloader-v1:{bot_id}:{digest}".encode(),
                         hashlib.sha256).hexdigest()
    return {"version": 1, "bot": bot_id, "digest": digest, "signature": signature}


def _signing_key(config: Config, *, create: bool) -> bytes:
    path = config.database_path.parent / KEY
    if create and not path.exists():
        fd, scratch = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(secrets.token_bytes(32))
                file.flush()
                os.fsync(file.fileno())
            try:
                os.link(scratch, path)
            except FileExistsError:
                pass
        finally:
            Path(scratch).unlink(missing_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        key = file.read(33)
    if len(key) != 32:
        raise BackupError("کلید امضای بکاپ معتبر نیست.")
    return key


def _cookie_name(name: str) -> bool:
    parts = name.split("/")
    if len(parts) == 1:
        return name == ".fallback-only" or (name.endswith(".txt") and name[:-4] in SITE)
    return (len(parts) == 2 and parts[0] in SITE and
            bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,80}\.txt", parts[1])))


def _cookies(config: Config):
    root = config.cookies_dir
    for path in sorted([*(root.glob("*.txt")), *(root.glob("*/*.txt")), root / ".fallback-only"]):
        name = path.relative_to(root).as_posix()
        if _cookie_name(name) and path.is_file() and not path.is_symlink() and not path.parent.is_symlink():
            with path.open("rb") as file:
                data = file.read(MAX_COOKIE_BYTES + 1)
            if len(data) > MAX_COOKIE_BYTES:
                raise BackupError("حجم یکی از فایل‌های کوکی از سقف بکاپ عبور کرد.")
            yield "cookies/" + name, data


def _signature(index: dict, key: bytes) -> str:
    payload = json.dumps(index, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key, b"downloader-backup-v2\0" + payload, hashlib.sha256).hexdigest()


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
        index = {"database.sqlite": _digest(snapshot)}
        archive.write(snapshot, "database.sqlite")
        for name, data in _cookies(config):
            archive.writestr(name, data)
            index[name] = hashlib.sha256(data).hexdigest()
        if len(index) >= MAX_MEMBERS:
            raise BackupError("تعداد فایل‌های بکاپ از سقف عبور کرد.")
        manifest = {"version": 2, "files": index, "signature": _signature(
            index, _signing_key(config, create=True))}
        archive.writestr("manifest.json", json.dumps(manifest))
    if archive_path.stat().st_size > MAX_ARCHIVE:
        raise BackupError("حجم بکاپ بیشتر از بیست مگابایت است.")
    return archive_path


def validate_backup(config: Config, archive_path: Path, snapshot: Path) -> dict[str, bytes]:
    cookies = {}
    try:
        if archive_path.stat().st_size > MAX_ARCHIVE:
            raise BackupError("حجم بکاپ بیشتر از بیست مگابایت است.")
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
            if (not 2 <= len(names) <= MAX_MEMBERS or len(set(names)) != len(names)
                    or not {"database.sqlite", "manifest.json"}.issubset(names)
                    or any(name not in {"database.sqlite", "manifest.json"} and (
                        not name.startswith("cookies/") or not _cookie_name(name[8:])) for name in names)):
                raise BackupError("ساختار فایل بکاپ معتبر نیست.")
            if archive.getinfo("manifest.json").file_size > 32768 or (
                archive.getinfo("database.sqlite").file_size > MAX_DATABASE
            ):
                raise BackupError("حجم فایل‌های داخل بکاپ معتبر نیست.")
            manifest = json.loads(archive.read("manifest.json"))
            if not isinstance(manifest, dict) or not isinstance(manifest.get("signature"), str):
                raise BackupError("امضای بکاپ معتبر نیست.")
            if manifest.get("version") == 2:
                index = manifest.get("files")
                if (not isinstance(index, dict) or set(index) != set(names) - {"manifest.json"}
                        or not hmac.compare_digest(_signature(index, _signing_key(config, create=False)),
                                                   manifest["signature"])):
                    raise BackupError("امضای بکاپ با این نصب مطابقت ندارد.")
                for name in index.keys() - {"database.sqlite"}:
                    entry = archive.getinfo(name)
                    if entry.file_size > MAX_COOKIE_BYTES:
                        raise BackupError("حجم یکی از فایل‌های کوکی معتبر نیست.")
                    data = archive.read(entry)
                    if hashlib.sha256(data).hexdigest() != index[name]:
                        raise BackupError("محتوای کوکی با فهرست بکاپ مطابقت ندارد.")
                    cookies[name[8:]] = data
            elif manifest.get("version") != 1 or len(names) != 2:
                raise BackupError("نسخهٔ بکاپ پشتیبانی نمی‌شود.")
            with archive.open("database.sqlite") as source, snapshot.open("wb") as output:
                while chunk := source.read(65536):
                    output.write(chunk)
                    if output.tell() > MAX_DATABASE:
                        raise BackupError("دیتابیس از سقف حجم عبور کرد.")
        if manifest["version"] == 2:
            if _digest(snapshot) != index["database.sqlite"]:
                raise BackupError("محتوای پایگاه داده با فهرست بکاپ مطابقت ندارد.")
        else:
            expected = _legacy_manifest(config, snapshot)
            if (any(manifest.get(field) != expected[field] for field in ("version", "bot", "digest"))
                    or not hmac.compare_digest(manifest["signature"], expected["signature"])):
                raise BackupError("امضای بکاپ با این ربات مطابقت ندارد.")
        with closing(sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            schema = list(source.execute("SELECT name, type, sql FROM sqlite_schema"))
            if not TABLES.issubset(name for name, kind, _ in schema if kind == "table") or any(
                kind in {"trigger", "view"} or (sql or "").upper().startswith("CREATE VIRTUAL")
                for _, kind, sql in schema
            ) or source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise BackupError("دیتابیس بکاپ معتبر نیست.")
        return cookies
    except (OSError, RuntimeError, sqlite3.Error, zipfile.BadZipFile, ValueError) as exc:
        if isinstance(exc, BackupError):
            raise
        raise BackupError("فایل بکاپ قابل خواندن نیست.") from exc


def restore(config: Config, archive: Path, *, journal: Path | None = None) -> Path:
    """Validate first, then restore an offline database and keep a recovery copy."""
    config.database_path.parent.mkdir(parents=True, exist_ok=True)
    with config.database_path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("برای بازیابی ابتدا سرویس ربات را متوقف کنید.") from exc
        return _restore_locked(config, archive, journal)


def _restore_locked(config: Config, archive: Path, journal: Path | None) -> Path:
    with tempfile.TemporaryDirectory(dir=config.database_path.parent) as tmp:
        snapshot = Path(tmp) / "restore.sqlite"
        cookies = validate_backup(config, archive, snapshot)
        fd, filename = tempfile.mkstemp(prefix="before-restore-", suffix=".sqlite",
                                        dir=config.database_path.parent)
        os.close(fd)
        previous = Path(filename)
        with closing(sqlite3.connect(config.database_path, timeout=1)) as target, closing(
            sqlite3.connect(previous)
        ) as copy, closing(sqlite3.connect(snapshot)) as source:
            target.backup(copy)
            recovery = previous.with_suffix(".cookies")
            recovery.mkdir(mode=0o700)
            radio_snapshot = previous.with_suffix(".radio")
            radio_snapshot.mkdir(mode=0o700)
            paths = {}
            for name in cookies:
                path = config.cookies_dir / name
                if path.is_symlink() or path.parent.is_symlink():
                    raise BackupError("مسیر کوکی برای بازیابی معتبر نیست.")
                paths[name] = path
                if path.exists():
                    _write_private(recovery / name, path.read_bytes())
            _write_private(recovery / "manifest.json", json.dumps(list(paths)).encode())
            if journal:
                write_json(journal, {"before": previous.name})
            try:
                source.backup(target)
                for name, data in cookies.items():
                    _write_private(paths[name], data)
                for queue in (config.database_path.parent / "radio").glob("queue-*.json"):
                    if re.fullmatch(r"queue--[0-9]+\.json", queue.name):
                        queue.replace(radio_snapshot / queue.name)
                target.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                copy.backup(target)
                _restore_cookies(config, recovery)
                _restore_radio(config, radio_snapshot)
                raise
        return previous


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _restore_cookies(config: Config, directory: Path) -> None:
    for name in json.loads((directory / "manifest.json").read_text()):
        if not _cookie_name(name):
            raise BackupError("نام فایل بازیابی معتبر نیست.")
        destination = config.cookies_dir / name
        before = directory / name
        if before.is_file():
            _write_private(destination, before.read_bytes())
        else:
            destination.unlink(missing_ok=True)


def rollback(config: Config, previous: Path) -> None:
    with config.database_path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(previous.resolve().as_uri() + "?mode=ro", uri=True)) as source, closing(
            sqlite3.connect(config.database_path, timeout=1)
        ) as target:
            source.backup(target)
        _restore_cookies(config, previous.with_suffix(".cookies"))
        _restore_radio(config, previous.with_suffix(".radio"))


def _restore_radio(config: Config, snapshot: Path) -> None:
    target = config.database_path.parent / "radio"
    for queue in snapshot.iterdir() if snapshot.is_dir() else ():
        if re.fullmatch(r"queue--[0-9]+\.json", queue.name):
            queue.replace(target / queue.name)


def main() -> None:
    parser = argparse.ArgumentParser(description="Restore a signed backup while the bot is offline.")
    parser.add_argument("archive", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--validate", action="store_true")
    mode.add_argument("--rollback", action="store_true")
    mode.add_argument("--create", action="store_true")
    parser.add_argument("--journal", type=Path)
    args = parser.parse_args()
    try:
        config = load_config()
        if args.validate:
            with tempfile.TemporaryDirectory(dir=config.database_path.parent) as directory:
                validate_backup(config, args.archive, Path(directory) / "database.sqlite")
        elif args.rollback:
            rollback(config, args.archive)
        elif args.create:
            with tempfile.TemporaryDirectory(dir=args.archive.parent) as directory:
                backup = create_backup(config, Path(directory))
                os.chmod(backup, 0o600)
                if args.archive.exists():
                    raise BackupError("فایل بکاپ مقصد از قبل وجود دارد.")
                os.replace(backup, args.archive)
        else:
            print(restore(config, args.archive, journal=args.journal))
    except (BackupError, OSError, sqlite3.Error) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
