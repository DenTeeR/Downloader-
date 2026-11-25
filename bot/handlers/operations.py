"""Private service diagnostics and notifications."""
from __future__ import annotations

import asyncio
import html
import shutil
from contextlib import suppress

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..platforms import PLATFORM_LABELS, Platform
from ..services.downloader import Downloader
from ..services.radio import Radio
from ..utils import fa, format_size
from .admin import admin_router, button
from .design import show

router = admin_router("operations")
events = Router(name="live-events")


async def health_view(screen: str, config: Config, db: Database, downloader: Downloader):
    lines = ["📊 <b>وضعیت ربات</b>", ""]
    if screen == "services":
        for platform, label in PLATFORM_LABELS.items():
            lines.append(f"▫️ {label} · {fa(len(downloader.cookies.paths(platform.value)))} حساب کوکی")
        lines.append(f"▫️ مخزن کوکی · {'فقط در صورت نیاز' if downloader.cookies.fallback_only() else 'همیشه با کوکی'}")
    elif screen == "speed":
        for platform, size, preparation, upload in await db.speed_samples():
            label = PLATFORM_LABELS[Platform(platform)]
            lines.append(f"▫️ {label} · {format_size(size)} · آماده‌سازی {preparation:.1f}s · ارسال {upload:.1f}s")
        if len(lines) == 2:
            lines.append("هنوز نمونه‌ای برای نمایش ثبت نشده.")
    elif screen == "server":
        disk = shutil.disk_usage(config.download_dir)
        lines += [f"▫️ فضای آزاد · {format_size(disk.free)}",
                  f"▫️ سقف فایل · {format_size(config.max_file_size)}",
                  f"▫️ ظرفیت دانلود هم‌زمان · {fa(config.max_concurrent_downloads)}",
                  f"▫️ Bot API · {'محلی' if config.bot_api_server else 'تلگرام'}"]
    else:
        stats = await db.stats()
        lines += [f"▫️ کاربران · {fa(stats['users'])}", f"▫️ دریافت موفق · {fa(stats['downloads'])}",
                  f"▫️ دریافت موفق امروز · {fa(stats['downloads_today'])}",
                  f"▫️ درخواست ناموفق · {fa(stats['failed'])}"]
    rows = [
        [button("📊 آمار", "health|overview"), button("🍪 سرویس‌ها", "health|services")],
        [button("🖥 سرور", "health|server"), button("⚡️ سرعت", "health|speed")],
        [button("🔄 تازه‌سازی", f"health|{screen}"), button("🔙 بازگشت", "admin|home")],
    ]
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
    if message.chat.type != ChatType.CHANNEL:
        if not message.from_user or not await db.is_admin(message.from_user.id, config):
            return
    is_start = message.video_chat_started is not None
    chat = message.chat.id
    if chat in radio.stations:
        if is_start and radio.stations[chat].queue:
            radio.start(chat)
        elif not is_start:
            await radio.stop(chat)
    title = html.escape(message.chat.title or str(message.chat.id))
    text = f"🎙 <b>{'پخش زنده شروع شد' if is_start else 'پخش زنده پایان یافت'}</b>\n{title}"
    if message.video_chat_ended:
        text += f"\nمدت · {fa(message.video_chat_ended.duration)} ثانیه"
    for admin_id in await db.admin_ids(config):
        with suppress(TelegramAPIError, TimeoutError):
            async with asyncio.timeout(5):
                await message.bot.send_message(admin_id, text)
