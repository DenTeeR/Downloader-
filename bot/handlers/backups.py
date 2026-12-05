"""Private, on-demand and scheduled SQLite backup delivery."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import tempfile
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..services.backups import MAX_ARCHIVE, BackupError, create_backup, validate_backup
from .admin import admin_router, button
from .design import show
from .updates import host_busy, submit_request

router = admin_router("backups")
log = logging.getLogger(__name__)
_sending = asyncio.Lock()


class RestoreBackup(StatesGroup):
    document = State()



async def send_backup(bot: Bot, chat_id: int, config: Config) -> None:
    if _sending.locked():
        return
    async with _sending:
        with TemporaryDirectory(prefix="downloader-backup-", dir=config.database_path.parent) as directory:
            file = await asyncio.to_thread(create_backup, config, Path(directory))
            await bot.send_document(chat_id, FSInputFile(file), protect_content=True)


async def scheduled_backups(bot: Bot, config: Config, db: Database) -> None:
    previous = None
    while True:
        for archive in config.database_path.parent.glob("restore-*.zip"):
            try:
                if time.time() - archive.stat().st_mtime > 3600:
                    archive.unlink()
            except FileNotFoundError:
                pass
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
async def backups(callback: CallbackQuery, bot: Bot, config: Config, db: Database, state: FSMContext) -> None:
    action = (callback.data or "").split("|")[1]
    if action == "import":
        if not config.enable_bot_updates:
            await callback.answer("بازیابی تلگرامی به سرویس نگهداری میزبان نیاز دارد.", show_alert=True)
            return
        await state.set_state(RestoreBackup.document)
        await callback.answer()
        await callback.message.answer("فایل ZIP امضاشدهٔ همین نصب را به‌صورت سند بفرستید.")
        return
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
                   [button("📥 بازیابی بکاپ", "backup|import")],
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


@router.message(StateFilter(RestoreBackup.document), F.document)
async def prepare_restore(message: Message, bot: Bot, config: Config, state: FSMContext) -> None:
    document = message.document
    if not document or not document.file_size or document.file_size > MAX_ARCHIVE:
        await message.answer("حجم سند باید حداکثر بیست مگابایت باشد.")
        return
    ident = secrets.token_hex(16)
    directory = config.database_path.parent
    archive = directory / f"restore-{ident}.zip"
    fd, filename = tempfile.mkstemp(dir=directory)
    os.close(fd)
    try:
        file = await bot.get_file(document.file_id)
        if not file.file_path:
            raise BackupError("دریافت سند از تلگرام انجام نشد.")
        await bot.download_file(file.file_path, destination=filename, timeout=60)
        with TemporaryDirectory(dir=directory) as scratch:
            await asyncio.to_thread(validate_backup, config, Path(filename), Path(scratch) / "database")
        with open(filename, "rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        os.replace(filename, archive)
    except (OSError, BackupError, TelegramAPIError, TimeoutError):
        await message.answer("فایل بکاپ دریافت یا تأیید نشد.")
        return
    finally:
        Path(filename).unlink(missing_ok=True)
    confirmation = await message.reply("با تأیید، داده‌های فعلی ربات با محتوای بکاپ جایگزین می‌شوند.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [button("تأیید بازیابی", f"restore|{ident}|yes", "danger"),
             button("لغو", f"restore|{ident}|no")],
        ]))
    await state.update_data(restore={"id": ident, "digest": digest, "message": confirmation.message_id,
                                     "expires": time.time() + 600})


@router.callback_query(F.data.startswith("restore|"), StateFilter(RestoreBackup.document))
async def confirm_restore(callback: CallbackQuery, state: FSMContext, config: Config) -> None:
    parts = (callback.data or "").split("|")
    message = callback.message
    staged = (await state.get_data()).get("restore", {})
    if (len(parts) != 3 or not isinstance(message, Message) or parts[1] != staged.get("id")
            or message.message_id != staged.get("message") or time.time() >= staged.get("expires", 0)):
        await callback.answer("درخواست منقضی شده است.", show_alert=True)
        return
    if parts[2] == "no":
        (config.database_path.parent / f"restore-{parts[1]}.zip").unlink(missing_ok=True)
        await state.clear()
        await callback.answer()
        await message.edit_text("بازیابی لغو شد.")
        return
    if parts[2] != "yes" or host_busy(config):
        await callback.answer("سرویس نگهداری اکنون مشغول است.", show_alert=True)
        return
    request = {"id": parts[1], "action": "restore", "digest": staged["digest"],
               "owner": callback.from_user.id, "chat": message.chat.id,
               "message": message.message_id, "created": int(time.time())}
    submit_request(config, request)
    await state.clear()
    await callback.answer()
    await message.edit_text("⏳ درخواست بازیابی به میزبان سپرده شد.")
