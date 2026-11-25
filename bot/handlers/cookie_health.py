"""Report expired local sessions and jars recently rejected by downloaders."""
from __future__ import annotations

import asyncio
import time
from contextlib import suppress

from aiogram import Bot, F
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from ..config import Config
from ..database import Database
from ..services.cookies import CookieError, CookiePool, parse_cookies
from ..services.downloader import Downloader
from .admin import admin_router, button
from .cookies import PLATFORMS
from .design import show

router = admin_router("cookie-health")
INTERVALS = (30, 60, 180, 360, 720, 1440)


def inspect_cookie_files(pool: CookiePool) -> tuple[list[str], list[str]]:
    lines = []
    invalid = []
    now = time.monotonic()
    for service, name in PLATFORMS.items():
        ok = expired = rejected = guests = 0
        for path in pool.paths(service):
            try:
                record = parse_cookies(path.read_text(encoding="utf-8"), service)
            except (OSError, CookieError, UnicodeError):
                expired += 1
                continue
            if pool.rejected.get(path, 0) > now:
                rejected += 1
            elif record.has_session:
                ok += 1
            else:
                guests += 1
        if expired or rejected:
            invalid.append(f"{name} · {expired + rejected}")
        lines.append(f"▫️ {name} · آماده {ok} · مهمان {guests} · نامعتبر {expired} · ردشده {rejected}")
    return lines, invalid


async def cookie_health_worker(bot: Bot, config: Config, db: Database, downloader: Downloader) -> None:
    last = time.monotonic()
    previously_invalid = []
    while True:
        minutes = int(await db.get_setting("cookies:interval") or 360)
        now = time.monotonic()
        if now - last >= 60 * minutes:
            last = now
            _, invalid = await asyncio.to_thread(inspect_cookie_files, downloader.cookies)
            if invalid and invalid != previously_invalid and await db.get_setting("cookies:alerts") != "off":
                text = "🍪 <b>وضعیت کوکی‌ها</b>\n" + "\n".join(invalid)
                for owner in await db.admin_ids(config):
                    with suppress(TelegramAPIError, TimeoutError):
                        async with asyncio.timeout(5):
                            await bot.send_message(owner, text)
            previously_invalid = invalid
        await asyncio.sleep(30)


@router.callback_query(F.data.startswith("cookiehealth|"))
async def cookie_health(callback: CallbackQuery, db: Database, downloader: Downloader) -> None:
    value = (callback.data or "").split("|")[1]
    await callback.answer()
    if value.isdecimal() and int(value) in INTERVALS:
        await db.set_setting("cookies:interval", value)
    if value == "alerts":
        current = await db.get_setting("cookies:alerts")
        await db.set_setting("cookies:alerts", "on" if current == "off" else "off")
    alerts = await db.get_setting("cookies:alerts") != "off"
    selected = int(await db.get_setting("cookies:interval") or 360)
    lines, _ = await asyncio.to_thread(inspect_cookie_files, downloader.cookies)
    rows = [
        [button(f"{'✅' if alerts else '❌'} هشدار خودکار", "cookiehealth|alerts")],
        [button(f"{n} دقیقه", f"cookiehealth|{n}", "success" if n == selected else None)
         for n in INTERVALS[:3]],
        [button(f"{n} دقیقه", f"cookiehealth|{n}", "success" if n == selected else None)
         for n in INTERVALS[3:]],
        [button("🔄 بررسی الآن", "cookiehealth|home"), button("🔙 بازگشت", "ck|home")],
    ]
    await show(callback, "🍪 <b>وضعیت کوکی‌ها</b>\n\n" + "\n".join(lines),
               InlineKeyboardMarkup(inline_keyboard=rows))
