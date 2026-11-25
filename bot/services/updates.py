"""Signed job files exchanged with the optional host-side updater."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

REQUEST = "update-request.json"
RESULT = "update-result.json"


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
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(token.encode(), b"downloader-update-v1\0" + canonical, hashlib.sha256).hexdigest()


def verified(data: dict, token: str, admins: set[int]) -> bool:
    if not token:
        return False
    try:
        return (
            isinstance(data["id"], str) and bool(re.fullmatch(r"[a-f0-9]{32}", data["id"]))
            and all(type(data[key]) is int for key in ("owner", "chat", "message", "created"))
            and data["owner"] in admins and data["message"] > 0 and data["chat"] != 0
            and 0 <= time.time() - data["created"] <= 600
            and hmac.compare_digest(signature(data, token), data["signature"])
        )
    except (KeyError, TypeError):
        return False


def host_update(root: Path) -> None:
    values = {}
    # The installer writes key=value entries. Never evaluate this file as shell.
    for line in (root / ".env").read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key in {"ENABLE_BOT_UPDATES", "BOT_TOKEN", "ADMIN_IDS"}:
            values[key] = value.strip().strip("'\042")
    if values.get("ENABLE_BOT_UPDATES", "").lower() not in {"1", "true", "yes", "on"}:
        return
    token = values.get("BOT_TOKEN", "")
    admins = {int(item.strip()) for item in values.get("ADMIN_IDS", "").split(",")
              if item.strip().isdecimal()}
    data_dir = root / "data"
    request_path = data_dir / REQUEST
    result_path = data_dir / RESULT
    request = read_json(request_path)
    if read_json(result_path).get("id") == request.get("id"):
        return
    if not verified(request, token, admins):
        return
    result = {"id": request["id"], "state": "running"}
    write_json(result_path, result)
    try:
        result["state"] = "done" if subprocess.run(
            ["/usr/local/bin/dlbot", "update"], cwd=root, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1200,
        ).returncode == 0 else "failed"
    except (OSError, subprocess.TimeoutExpired):
        result["state"] = "failed"
    write_json(result_path, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    host_update(parser.parse_args().root.resolve())
