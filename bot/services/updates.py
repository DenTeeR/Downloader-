"""Signed job files exchanged with the optional host-side updater."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from contextlib import closing

REQUEST = "update-request.json"
RESULT = "update-result.json"
HEARTBEAT = "runtime-health.json"
RECOVERY = "maintenance-recovery.json"
PENDING = "maintenance-pending.json"


def read_json(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                return {}
            data = json.loads(file.read(4096))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path: Path, data: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def signature(data: dict, token: str) -> str:
    payload = {key: data[key] for key in ("id", "owner", "chat", "message", "created")}
    if "action" in data:
        payload["action"] = data["action"]
    if "digest" in data:
        payload["digest"] = data["digest"]
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(token.encode(), b"downloader-update-v1\0" + canonical, hashlib.sha256).hexdigest()


def verified(data: dict, token: str, admins: set[int]) -> bool:
    if not token:
        return False
    try:
        return (
            isinstance(data["id"], str) and bool(re.fullmatch(r"[a-f0-9]{32}", data["id"]))
            and all(type(data[key]) is int for key in ("owner", "chat", "message", "created"))
            and data.get("action", "update") in {"update", "restore", "rollback"}
            and (data.get("action") != "restore" or (
                isinstance(data.get("digest"), str) and re.fullmatch(r"[a-f0-9]{64}", data["digest"])))
            and data["owner"] in admins and data["message"] > 0 and data["chat"] != 0
            and 0 <= time.time() - data["created"] <= 600
            and hmac.compare_digest(signature(data, token), data["signature"])
        )
    except (KeyError, TypeError):
        return False


class Maintenance:
    def __init__(self, root: Path) -> None:
        self.root, self.data = root, root / "data"
        self.private = root / ".git" / "downloader-maintenance"
        self.private.mkdir(mode=0o700, exist_ok=True)
        values = self.variables(root / ".install-mode")
        self.docker = values.get("INSTALL_MODE") == "docker"
        self.compose = ["docker", "compose"]
        if values.get("LOCAL_API") == "1":
            self.compose.extend(["--profile", "local-api"])

    @staticmethod
    def variables(path: Path) -> dict:
        return {
            key: value.strip().strip("'\"") for line in path.read_text().splitlines()
            for key, separator, value in (line.strip().partition("="),)
            if separator and re.fullmatch(r"[A-Z_]+", key)
        }

    def run(self, args: list[str], *, timeout: int = 180, capture: bool = False) -> str:
        result = subprocess.run(args, cwd=self.root, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, check=True, text=True, timeout=timeout)
        return result.stdout.strip() if capture else ""

    def git(self, *args: str) -> str:
        return self.run(["git", *args], capture=True)

    def stop(self) -> None:
        self.run([*self.compose, "stop", "bot"] if self.docker
                 else ["systemctl", "stop", "downloader-bot"])

    def start(self) -> None:
        (self.data / HEARTBEAT).unlink(missing_ok=True)
        started = time.time()
        self.run([*self.compose, "up", "-d", "bot"] if self.docker
                 else ["systemctl", "start", "downloader-bot"])
        entrypoint = self.root / "bot" / "__main__.py"
        expects_heartbeat = entrypoint.is_file() and "create_task(heartbeat(config))" in entrypoint.read_text()
        deadline = time.monotonic() + 75
        consecutive = 0
        while time.monotonic() < deadline:
            value = read_json(self.data / HEARTBEAT).get("time")
            if type(value) in {int, float} and value >= started:
                return
            if not expects_heartbeat:
                check = [*self.compose, "ps", "--status", "running", "-q", "bot"] if self.docker else [
                    "systemctl", "is-active", "downloader-bot",
                ]
                try:
                    running = bool(self.run(check, timeout=5, capture=True))
                except subprocess.SubprocessError:
                    running = False
                consecutive = consecutive + 1 if running else 0
                if consecutive >= 3:
                    return
            time.sleep(2)
        raise RuntimeError("runtime health check did not pass")

    def build(self) -> None:
        if self.docker:
            self.run([*self.compose, "build", "bot"], timeout=840)
        else:
            self.run([".venv/bin/python", "-m", "pip", "install", "-r", "requirements.txt"], timeout=840)

    def backup_command(self, name: str, *options: str, journal: str | None = None) -> str:
        if self.docker:
            command = [*self.compose, "run", "--rm", "-T", "--no-deps", "bot", "python",
                       "-m", "bot.services.backups", f"/app/data/{name}"]
        else:
            command = [".venv/bin/python", "-m", "bot.services.backups", str(self.data / name)]
        if journal:
            options += ("--journal", f"/app/data/{journal}" if self.docker else str(self.data / journal))
        return self.run([*command, *options], capture=True)

    def admins(self, values: dict) -> set[int]:
        authorized = {int(item.strip()) for item in values.get("ADMIN_IDS", "").split(",")
                      if item.strip().isdecimal()}
        path = self.data / "bot.db"
        if not path.is_file():
            return authorized
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                rows = db.execute("SELECT user_id,granted_by FROM administrators").fetchall()
        except sqlite3.Error:
            return authorized
        while grants := {user for user, source in rows if source in authorized} - authorized:
            authorized.update(grants)
        return authorized

    def snapshot_db(self, name: str) -> None:
        source = self.data / "bot.db"
        if source.is_file():
            fd, stage = tempfile.mkstemp(dir=self.private)
            os.close(fd)
            try:
                with closing(sqlite3.connect(source)) as current, closing(sqlite3.connect(stage)) as backup:
                    current.backup(backup)
                os.replace(stage, self.private / name)
            finally:
                Path(stage).unlink(missing_ok=True)

    def revert_db(self, name: str) -> None:
        snapshot = self.private / name
        if snapshot.is_file():
            with closing(sqlite3.connect(snapshot)) as old, closing(sqlite3.connect(self.data / "bot.db")) as current:
                old.backup(current)

    def complete_update(self, journal: dict) -> None:
        branch, current, target = (journal[key] for key in ("branch", "current", "target"))
        branch_ref = "refs/heads/" + branch
        if self.git("rev-parse", branch_ref) == current:
            self.git("update-ref", branch_ref, target, current)
        self.git("switch", branch)
        write_json(self.private / RECOVERY, {"installed": target, "previous": current})
        (self.private / journal["checkpoint"]).unlink(missing_ok=True)

    def recover(self) -> None:
        path = self.private / PENDING
        journal = read_json(path)
        if not journal:
            return
        current = read_json(self.data / RESULT)
        if journal.get("verified"):
            if journal["action"] != "restore":
                self.complete_update(journal)
            state = "done"
        else:
            self.stop()
            if journal["action"] == "restore":
                before = read_json(self.data / journal["restore_log"]).get("before", "")
                if re.fullmatch(r"before-restore-[a-zA-Z0-9_-]+\.sqlite", before):
                    self.backup_command(before, "--rollback")
            else:
                self.git("switch", journal["branch"])
                self.revert_db(journal["checkpoint"])
                self.build()
                (self.private / journal["checkpoint"]).unlink(missing_ok=True)
            self.start()
            state = "failed"
        if current.get("id") == journal.get("id"):
            write_json(self.data / RESULT, {**current, "state": state})
        if journal["action"] == "restore":
            (self.data / journal["restore_log"]).unlink(missing_ok=True)
            (self.data / ("restore-" + journal["id"] + ".zip")).unlink(missing_ok=True)
        path.unlink()

    def update(self, result: dict, *, rollback: bool = False) -> None:
        if self.git("status", "--porcelain", "--untracked-files=no"):
            raise RuntimeError("tracked files are modified")
        branch = self.git("symbolic-ref", "--short", "HEAD")
        current = self.git("rev-parse", "HEAD")
        record = read_json(self.private / RECOVERY)
        if rollback:
            if record.get("installed") != current or not re.fullmatch(r"[a-f0-9]{40}", record.get("previous", "")):
                raise RuntimeError("rollback unavailable")
            target = record["previous"]
        else:
            self.git("fetch", "--prune")
            target = self.git("rev-parse", "@{upstream}")
            self.git("merge-base", "--is-ancestor", current, target)
        if current == target:
            return
        checkpoint = "pre-update-" + result["id"] + ".sqlite"
        journal = {"id": result["id"], "action": "update", "branch": branch, "current": current,
                   "target": target, "checkpoint": checkpoint}
        write_json(self.private / PENDING, journal)
        self.git("switch", "--detach", target)
        self.stage(result, "build")
        self.build()
        self.stage(result, "health")
        self.stop()
        self.snapshot_db(checkpoint)
        self.start()
        write_json(self.private / PENDING, {**journal, "verified": True})
        self.complete_update(journal)
        (self.private / PENDING).unlink()
        result["from"], result["to"] = current[:7], target[:7]

    def restore(self, request: dict, result: dict) -> None:
        name = "restore-" + request["id"] + ".zip"
        path = self.data / name
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 20 * 1024 * 1024 or not hmac.compare_digest(
                hashlib.file_digest(file, "sha256").hexdigest(), request["digest"]
            ):
                raise RuntimeError("restore archive mismatch")
        try:
            self.backup_command(name, "--validate")
        except Exception:
            path.unlink(missing_ok=True)
            raise
        self.stage(result, "health")
        restore_log = "restore-" + request["id"] + ".json"
        journal = {"id": request["id"], "action": "restore", "restore_log": restore_log}
        write_json(self.private / PENDING, journal)
        self.stop()
        self.backup_command(name, "--offline", journal=restore_log)
        self.start()
        write_json(self.private / PENDING, {**journal, "verified": True})
        (self.data / restore_log).unlink(missing_ok=True)
        path.unlink(missing_ok=True)
        (self.private / PENDING).unlink()

    def stage(self, result: dict, stage: str) -> None:
        result["stage"] = stage
        write_json(self.data / RESULT, result)


def host_update(root: Path, action: str | None = None) -> bool:
    data = root / "data"
    data.mkdir(exist_ok=True)
    private = root / ".git" / "downloader-maintenance"
    try:
        private.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        return False
    with (private / "maintenance.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            service = Maintenance(root)
            service.recover()
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
            return False
        request = read_json(data / REQUEST)
        result = read_json(data / RESULT)
        if action is None:
            values = service.variables(root / ".env")
            if values.get("ENABLE_BOT_UPDATES", "").lower() not in {"1", "true", "yes", "on"}:
                return False
            if result.get("id") == request.get("id") or not verified(
                request, values.get("BOT_TOKEN", ""), service.admins(values)
            ):
                return False
            action = request.get("action", "update")
        else:
            request = {"id": os.urandom(16).hex()}
        if action == "backup":
            name = f"manual-backup-{time.strftime('%Y%m%d-%H%M%S')}-{request['id'][:6]}.zip"
            try:
                service.backup_command(name, "--create")
            except (OSError, ValueError, subprocess.SubprocessError):
                return False
            print(data / name)
            return True
        result = {"id": request["id"], "state": "running", "action": action}
        service.stage(result, "validate")
        try:
            if action == "restore":
                service.restore(request, result)
            else:
                service.update(result, rollback=action == "rollback")
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
            try:
                service.recover()
            except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
                result["state"] = "failed"
                result["stage"] = "recovery"
            else:
                result["state"] = "failed"
        else:
            result["state"] = "done"
        write_json(data / RESULT, result)
        return result["state"] == "done"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--action", choices=("update", "rollback", "backup"))
    args = parser.parse_args()
    ok = host_update(args.root.resolve(), args.action)
    if args.action:
        if not ok:
            raise SystemExit("Maintenance failed. Inspect the installation state.")
        if args.action != "backup":
            print("Maintenance completed.")
