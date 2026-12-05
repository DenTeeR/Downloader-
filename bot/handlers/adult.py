"""Private adult service controls and restart-safe removal of delivered media."""
from __future__ import annotations

import asyncio
import time

from aiogram import Bot, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from ..database import Database
from ..platforms import ADULT_PLATFORMS, PLATFORM_LABELS
from .admin import admin_router, button
from .design import show

router = admin_router("adult")
OPTIONS = {platform.value: PLATFORM_LABELS[platform] for platform in ADULT_PLATFORMS}
DELAY = (10, 30, 60, 180)


@router.callback_query(F.data.startswith("adult|"))
async def adult_features(callback: CallbackQuery, db: Database) -> None:
    action = (callback.data or "").split("|", 1)[1]
    await callback.answer()
    flags = {
        "admins": "فقط مدیران", "groups": "فعال در گروه", "delete_source": "حذف لینک ورودی",
        "delete:private": "حذف فایل در پی‌وی", "delete:groups": "حذف فایل در گروه",
    }
    if action == "handoff":
        await db.set_setting("adult:handoff", "off" if await db.get_setting("adult:handoff") == "on" else "on")
    if action == "handoff_delay":
        delays = (30, 60, 120, 300, 600)
        current = int(await db.get_setting("adult:handoff_delay") or "120")
        if current not in delays:
            current = 120
        await db.set_setting("adult:handoff_delay", str(delays[(delays.index(current) + 1) % len(delays)]))
    if action in flags or action in OPTIONS:
        key = f"adult:{action}"
        current = await db.get_setting(key) or ("on" if action in flags else "off")
        await db.set_setting(key, "off" if current == "on" else "on")
    parts = action.split(":")
    if len(parts) == 2 and parts[0] in OPTIONS and parts[1] in {"cover", "video"}:
        key = f"adult:{action}"
        await db.set_setting(key, "on" if await db.get_setting(key) == "off" else "off")
    if action == "delay":
        delay = int(await db.get_setting("adult:delay") or DELAY[0])
        await db.set_setting("adult:delay", str(DELAY[(DELAY.index(delay) + 1) % len(DELAY)]))
    rows = []
    for key, label in {**OPTIONS, **flags}.items():
        on = (await db.get_setting(f"adult:{key}") or ("on" if key in flags else "off")) == "on"
        row = [button(f"{'✅' if on else '❌'} {label}", f"adult|{key}")]
        if key in OPTIONS and on:
            for scope, caption in (("cover", "کاور"), ("video", "ویدیو")):
                visible = await db.get_setting(f"adult:{key}:{scope}") != "off"
                row.append(button(f"{'✅' if visible else '❌'} اسپویلر {caption}", f"adult|{key}:{scope}"))
        rows.append(row)
    delay = await db.get_setting("adult:delay") or str(DELAY[0])
    rows.append([button(f"⏱ زمان حذف · {delay} ثانیه", "adult|delay")])
    handoff = await db.get_setting("adult:handoff") == "on"
    handoff_delay = await db.get_setting("adult:handoff_delay") or "120"
    rows.append([button(f"{'✅' if handoff else '❌'} ارسال با ربات دوم", "adult|handoff"),
                 button(f"⏱ لینک · {handoff_delay} ثانیه", "adult|handoff_delay")])
    rows.append([button("🔙 بازگشت", "ft|home")])
    await show(callback, "🔞 <b>سرویس‌های ۱۸+</b>", InlineKeyboardMarkup(inline_keyboard=rows))


async def timed_deletes(bot: Bot, db: Database, *, companion: bool = False) -> None:
    while True:
        async with db.db.execute(
            "SELECT chat,message,attempts FROM timed_deletes WHERE bot_id=? AND expires<=? ORDER BY expires LIMIT 20",
            (bot.id if companion else 0, time.time())
        ) as cursor:
            records = await cursor.fetchall()
        for chat, message, attempts in records:
            retry = 0
            try:
                async with asyncio.timeout(15):
                    await bot.delete_message(chat, message)
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
            except TelegramRetryAfter as exc:
                retry = exc.retry_after + 1
            except (TelegramAPIError, TimeoutError):
                retry = 15 * (attempts + 1)
            if retry and attempts < 4:
                await db.db.execute("UPDATE timed_deletes SET expires=?,attempts=attempts+1 WHERE chat=? AND message=?",
                                    (time.time() + retry, chat, message))
            else:
                await db.db.execute("DELETE FROM timed_deletes WHERE chat=? AND message=?", (chat, message))
            await db.db.commit()
        await asyncio.sleep(2)
