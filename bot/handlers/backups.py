"""Private, on-demand and scheduled SQLite backup delivery."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..services.backups import BackupError, create_backup
from .admin import admin_router, button
from .design import show

router = admin_router("backups")
log = logging.getLogger(__name__)
_sending = asyncio.Lock()


async def send_backup(bot: Bot, chat_id: int, config: Config) -> None:
    if _sending.locked():
        return
    async with _sending:
        with TemporaryDirectory(prefix="downloader-backup-") as directory:
            file = await asyncio.to_thread(create_backup, config, Path(directory))
            await bot.send_document(chat_id, FSInputFile(file), protect_content=True)


async def scheduled_backups(bot: Bot, config: Config, db: Database) -> None:
    previous = None
    while True:
        schedule = await db.get_setting("backup:schedule")
        if schedule:
            owner, minutes = json.loads(schedule)
            now = asyncio.get_running_loop().time()
            due = previous is None or previous[0] != schedule or now >= previous[1]
            if due and await db.is_admin(owner, config):
                previous = (schedule, now + minutes * 60)
                try:
                    await send_backup(bot, owner, config)
                except (OSError, BackupError, TelegramAPIError):
                    log.warning("Scheduled database backup could not be delivered")
        else:
            previous = None
        await asyncio.sleep(30)


@router.callback_query(F.data.startswith("backup|"))
async def backups(callback: CallbackQuery, bot: Bot, config: Config, db: Database) -> None:
    action = (callback.data or "").split("|")[1]
    await callback.answer()
    if action == "send" and isinstance(callback.message, Message):
        try:
            await send_backup(bot, callback.from_user.id, config)
        except (OSError, BackupError, TelegramAPIError):
            await callback.message.answer("ارسال بکاپ انجام نشد.")
        return
    if action == "stop":
        await db.set_setting("backup:schedule", "")
    schedule = await db.get_setting("backup:schedule")
    interval = f"هر {json.loads(schedule)[1]} دقیقه" if schedule else "خاموش"
    await show(callback, f"💾 <b>بکاپ دیتابیس</b>\nارسال خودکار · {interval}\n"
               "برای زمان‌بندی <code>/backup_every 60</code> را بفرستید.",
               InlineKeyboardMarkup(inline_keyboard=[
                   [button("ارسال بکاپ الآن", "backup|send", "primary")],
                   [button("خاموش‌کردن ارسال خودکار", "backup|stop")],
                   [button("🔙 بازگشت", "admin|home")],
               ]))


@router.message(Command("backup_every"), F.text)
async def backup_every(message: Message, db: Database) -> None:
    values = message.text.split()
    if len(values) != 2 or not values[1].isdecimal() or len(values[1]) > 5 or (
        not 1 <= int(values[1]) <= 10080
    ):
        await message.answer("فاصله را به دقیقه بنویسید. نمونه <code>/backup_every 60</code>")
        return
    await db.set_setting("backup:schedule", json.dumps([message.from_user.id, int(values[1])]))
    await message.answer("بکاپ خودکار برای این گفت‌وگو فعال شد.")
