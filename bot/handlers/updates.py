"""Let bootstrap administrators opt in to a fixed host update from Telegram."""
from __future__ import annotations

import asyncio
import hmac
import secrets
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..services.updates import REQUEST, RESULT, read_json, signature, write_json
from ..utils import TTLStore
from .admin import button

router = Router(name="updates")
panels = TTLStore(ttl=600)
LABELS = {
    "queued": "⏳ درخواست به سرویس به‌روزرسانی سپرده شد.",
    "running": "⏳ سرویس میزبان در حال به‌روزرسانی است.",
    "done": "✅ فرمان به‌روزرسانی سرور کامل شد.",
    "failed": "❌ فرمان به‌روزرسانی سرور ناموفق بود.",
    "expired": "⌛️ سرویس میزبان درخواست را تحویل نگرفت.",
}


@router.message(Command("update"))
async def update_menu(message: Message, config: Config, db: Database) -> None:
    user = message.from_user
    if not user or user.id not in config.admin_ids:
        return
    if message.chat.id < 0 and await db.get_setting("feature:groups") == "off":
        return
    if not config.enable_bot_updates:
        await message.reply("به‌روزرسانی از تلگرام روی میزبان فعال نشده است.")
        return
    token = panels.put((user.id, message.chat.id, message.message_thread_id))
    await message.reply("⬆️ <b>به‌روزرسانی ربات</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [button("شروع به‌روزرسانی", f"update|{token}", "primary")],
    ]))


@router.callback_query(F.data.startswith("update|"))
async def update_click(callback: CallbackQuery, config: Config, db: Database) -> None:
    token = (callback.data or "").split("|", 1)[1]
    message = callback.message
    owner = callback.from_user.id
    if not config.enable_bot_updates or owner not in config.admin_ids or not isinstance(message, Message):
        await callback.answer()
        return
    if panels.get(token) != (owner, message.chat.id, message.message_thread_id):
        await callback.answer("این منو متعلق به شما نیست یا منقضی شده است.", show_alert=True)
        return
    if message.chat.id < 0 and await db.get_setting("feature:groups") == "off":
        await callback.answer()
        return
    directory = config.database_path.parent
    previous = read_json(directory / REQUEST)
    result = read_json(directory / RESULT)
    if previous:
        alive = time.time() - previous.get("created", 0) < 1200
        if alive and (previous.get("id") != result.get("id") or result.get("state") == "running"):
            await callback.answer("یک به‌روزرسانی در حال انجام است.", show_alert=True)
            return
    panels.pop(token)
    request = {"id": secrets.token_hex(16), "owner": owner, "chat": message.chat.id,
               "message": message.message_id, "created": int(time.time())}
    request["signature"] = signature(request, config.bot_token)
    write_json(directory / REQUEST, request)
    await callback.answer()
    await message.edit_text(LABELS["queued"])


async def update_status(bot: Bot, config: Config) -> None:
    if not config.enable_bot_updates:
        return
    directory = config.database_path.parent
    last = None
    while True:
        request = read_json(directory / REQUEST)
        result = read_json(directory / RESULT)
        state = result.get("state") if request and result.get("id") == request.get("id") else None
        if request and not state and time.time() - request.get("created", 0) > 600:
            state = "expired"
        if state == "running" and time.time() - request.get("created", 0) > 1800:
            state = "failed"
        key = (request.get("id"), state)
        if key != last and state in LABELS and request.get("owner") in config.admin_ids and (
            type(request.get("chat")) is int and type(request.get("message")) is int and
            all(field in request for field in ("id", "owner", "created")) and
            isinstance(request.get("signature"), str) and
            hmac.compare_digest(signature(request, config.bot_token), request["signature"])
        ):
            try:
                await bot.edit_message_text(LABELS[state], chat_id=request["chat"],
                                            message_id=request["message"], request_timeout=10)
            except TelegramAPIError as exc:
                if "not modified" in str(exc) or "not found" in str(exc):
                    last = key
            else:
                last = key
        await asyncio.sleep(12)
