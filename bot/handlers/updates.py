"""Let bootstrap administrators opt in to a fixed host update from Telegram."""
from __future__ import annotations

import asyncio
import hmac
import re
import secrets
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..services.updates import HEARTBEAT, REQUEST, RESULT, read_json, signature, write_json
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


def host_busy(config: Config) -> bool:
    directory = config.database_path.parent
    previous, result = read_json(directory / REQUEST), read_json(directory / RESULT)
    return bool(previous and time.time() - previous.get("created", 0) < 1200 and (
        previous.get("id") != result.get("id") or result.get("state") == "running"
    ))


def submit_request(config: Config, request: dict) -> None:
    request["signature"] = signature(request, config.bot_token)
    write_json(config.database_path.parent / REQUEST, request)


async def heartbeat(config: Config) -> None:
    while True:
        write_json(config.database_path.parent / HEARTBEAT, {"time": time.time()})
        await asyncio.sleep(5)


@router.message(Command("update"))
async def update_menu(message: Message, config: Config, db: Database) -> None:
    user = message.from_user
    if not user or not await db.is_admin(user.id, config):
        return
    if message.chat.id < 0 and await db.get_setting("feature:groups") == "off":
        return
    if not config.enable_bot_updates:
        await message.reply("به‌روزرسانی از تلگرام روی میزبان فعال نشده است.")
        return
    panel = await message.reply("⬆️ <b>به‌روزرسانی ربات</b>")
    token = panels.put((user.id, message.chat.id, message.message_thread_id, panel.message_id))
    await panel.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [button("شروع به‌روزرسانی", f"update|{token}|update", "primary")],
        [button("بازگشت به نسخهٔ قبلی", f"update|{token}|rollback", "danger")],
    ]))


@router.callback_query(F.data.startswith("update|"))
async def update_click(callback: CallbackQuery, config: Config, db: Database) -> None:
    parts = (callback.data or "").split("|")
    if len(parts) != 3 or parts[2] not in {"update", "rollback"}:
        await callback.answer()
        return
    _, token, action = parts
    message = callback.message
    owner = callback.from_user.id
    if not config.enable_bot_updates or not await db.is_admin(owner, config) or not isinstance(message, Message):
        await callback.answer()
        return
    if panels.get(token) != (owner, message.chat.id, message.message_thread_id, message.message_id):
        await callback.answer("این منو متعلق به شما نیست یا منقضی شده است.", show_alert=True)
        return
    if message.chat.id < 0 and await db.get_setting("feature:groups") == "off":
        await callback.answer()
        return
    if host_busy(config):
        await callback.answer("یک عملیات نگهداری در حال انجام است.", show_alert=True)
        return
    panels.pop(token)
    request = {"id": secrets.token_hex(16), "owner": owner, "chat": message.chat.id,
               "message": message.message_id, "created": int(time.time()), "action": action}
    submit_request(config, request)
    await callback.answer()
    await message.edit_text(LABELS["queued"])


async def update_status(bot: Bot, config: Config, db: Database) -> None:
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
        stage = result.get("stage")
        key = (request.get("id"), state, stage)
        if key != last and state in LABELS and await db.is_admin(request.get("owner", 0), config) and (
            type(request.get("chat")) is int and type(request.get("message")) is int and
            all(field in request for field in ("id", "owner", "created")) and
            isinstance(request.get("signature"), str) and
            hmac.compare_digest(signature(request, config.bot_token), request["signature"])
        ):
            try:
                text = LABELS[state]
                action = request.get("action", "update")
                if action == "restore":
                    text = {"running": "⏳ بازیابی بکاپ در میزبان در حال انجام است.",
                            "done": "✅ بازیابی انجام شد و ربات دوباره در حال اجراست.",
                            "failed": "❌ بازیابی تأیید نشد."}.get(state, text)
                elif state == "running":
                    text = {"build": "⏳ نسخهٔ تازه در حال آماده‌سازی است.",
                            "health": "⏳ راه‌اندازی دوباره و بررسی سلامت ربات."}.get(stage, text)
                if state == "done" and all(re.fullmatch(r"[a-f0-9]{7}", str(result.get(key, "")))
                                           for key in ("from", "to")):
                    text += f"\n<code>{result['from']} → {result['to']}</code>"
                await bot.edit_message_text(text, chat_id=request["chat"],
                                            message_id=request["message"], request_timeout=10)
            except TelegramAPIError as exc:
                if "not modified" in str(exc) or "not found" in str(exc):
                    last = key
            else:
                last = key
        await asyncio.sleep(12)
