"""Private service diagnostics and notifications."""
from __future__ import annotations

import asyncio
import html
import os
from datetime import datetime
import shutil
from contextlib import suppress

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..platforms import PLATFORM_LABELS
from ..services.downloader import Downloader
from ..services.radio import Radio
from ..utils import fa, format_size
from .admin import admin_router, button
from .design import show
from .cookie_health import inspect_cookie_files

router = admin_router("operations")
events = Router(name="live-events")


async def health_view(screen: str, config: Config, db: Database, downloader: Downloader):
    lines = ["📊 <b>وضعیت ربات</b>", ""]
    primary, _, selection = screen.partition("|")
    if primary == "services":
        for key, success, total in await db.service_stats(7):
            label = PLATFORM_LABELS.get(key, key)
            lines.append(f"▫️ {html.escape(label)} · {fa(success)} موفق · {fa(total-success)} خطا · {fa(round(100*success/total))}٪")
    elif primary == "cookies":
        statuses, _ = await asyncio.to_thread(inspect_cookie_files, downloader.cookies)
        lines += statuses
        interval = int(await db.get_setting("cookies:interval") or 360)
        lines.append(f"فاصلهٔ بررسی محلی · {fa(interval)} دقیقه")
    elif primary == "errors":
        for platform, reason, created in await db.recent_errors():
            label = PLATFORM_LABELS.get(platform, platform)
            date = datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M")
            lines.append(f"▫️ {date} · {html.escape(label)} · <code>{html.escape(reason)}</code>")
    elif primary == "speed":
        if selection and selection not in PLATFORM_LABELS:
            selection = ""
        for platform, size, preparation, upload in await db.speed_samples(selection or None):
            label = PLATFORM_LABELS.get(platform, platform)
            bottleneck = "ارسال" if upload >= preparation else "آماده‌سازی"
            lines.append(f"▫️ {html.escape(label)} · {format_size(size)} · آماده‌سازی {preparation:.1f}s"
                         f" · ارسال {upload:.1f}s · {bottleneck}")
    elif primary == "server":
        disk = shutil.disk_usage(config.download_dir)
        queue = await db.queue_counts()
        lines += [f"▫️ فضای آزاد · {format_size(disk.free)}",
                  f"▫️ سقف فایل · {format_size(config.max_file_size)}",
                  f"▫️ ظرفیت دانلود هم‌زمان · {fa(config.max_concurrent_downloads)}",
                  f"▫️ صف · {fa(queue.get('queued', 0))} منتظر · {fa(queue.get('running', 0))} فعال",
                  f"▫️ بار سیستم · {os.getloadavg()[0]:.2f}",
                  f"▫️ Bot API · {'محلی' if config.bot_api_server else 'تلگرام'}"]
    else:
        stats = await db.stats()
        lines += [f"▫️ کاربران · {fa(stats['users'])}",
                  f"▫️ فعال در ۲۴ ساعت · {fa(await db.active_since(1))}",
                  f"▫️ فعال در ۷ روز · {fa(await db.active_since(7))}"]
        for days in (1, 7, 30):
            data = await db.service_stats(days)
            succeeded, total = sum(row[1] for row in data), sum(row[2] for row in data)
            percent = round(100 * succeeded / total) if total else 0
            lines.append(f"▫️ {fa(days)} روز · {fa(succeeded)} موفق · {fa(total-succeeded)} خطا · {fa(percent)}٪ موفق")
    if len(lines) == 2:
        lines.append("هنوز نمونه‌ای برای نمایش ثبت نشده.")
    rows = [
        [button("📊 آمار", "health|overview"), button("🧩 سرویس‌ها", "health|services")],
        [button("🍪 کوکی‌ها", "health|cookies"), button("🚨 خطاها", "health|errors")],
        [button("🖥 سرور", "health|server"), button("⚡️ سرعت", "health|speed")],
    ]
    if primary == "speed":
        services = [platform for platform in PLATFORM_LABELS if platform.value != "deezer"]
        for start in range(0, len(services), 3):
            rows.append([button(PLATFORM_LABELS[p], f"health|speed|{p.value}")
                         for p in services[start:start + 3]])
    rows.append([button("🔄 تازه‌سازی", f"health|{screen}"), button("🔙 بازگشت", "admin|home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("health"), F.chat.type == ChatType.PRIVATE)
async def health(message: Message, config: Config, db: Database, downloader: Downloader) -> None:
    text, markup = await health_view("overview", config, db, downloader)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("health|"), F.message.chat.type == ChatType.PRIVATE)
async def health_callback(callback: CallbackQuery, config: Config, db: Database,
                          downloader: Downloader) -> None:
    await callback.answer()
    screen = (callback.data or "").split("|", 1)[1]
    await show(callback, *(await health_view(screen, config, db, downloader)))


@events.message(F.video_chat_started | F.video_chat_ended)
@events.channel_post(F.video_chat_started | F.video_chat_ended)
async def video_chat(message: Message, config: Config, db: Database, radio: Radio) -> None:
    is_start = message.video_chat_started is not None
    chat = message.chat.id
    if await db.get_setting("feature:radio") != "off" or not is_start:
        await radio.set_live(chat, is_start)
    if message.chat.type != ChatType.CHANNEL and (
        not message.from_user or not await db.is_admin(message.from_user.id, config)
    ):
        return
    title = html.escape(message.chat.title or str(message.chat.id))
    text = f"🎙 <b>{'پخش زنده شروع شد' if is_start else 'پخش زنده پایان یافت'}</b>\n{title}"
    if message.video_chat_ended:
        text += f"\nمدت · {fa(message.video_chat_ended.duration)} ثانیه"
    for admin_id in await db.admin_ids(config):
        with suppress(TelegramAPIError, TimeoutError):
            async with asyncio.timeout(5):
                await message.bot.send_message(admin_id, text)
