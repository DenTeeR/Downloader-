"""Let private bot administrators verify and set required channels."""
from __future__ import annotations

import html
import json
import re
from dataclasses import asdict

from aiogram import Bot, F
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..config import _parse_channels
from ..database import Database
from ..middlewares import ForceJoinMiddleware
from .admin import admin_router, button
from .design import show

router = admin_router("membership")


class Membership(StatesGroup):
    channels = State()


async def view(force_join: ForceJoinMiddleware, db: Database):
    channels = await force_join.channels()
    text = "☑️ <b>عضویت اجباری</b>\n" + (
        "\n".join(f"▫️ {html.escape(channel.chat_id)}" for channel in channels) or "خاموش است."
    )
    groups = await db.get_setting("membership:groups") != "off"
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [button("ویرایش کانال‌ها", "membership|edit")],
        [button(f"{'✅' if groups else '❌'} عضویت مدیر گروه کافی است", "membership|groups")],
        [button("🔙 بازگشت", "ft|home")],
    ])
    return text, markup


@router.callback_query(F.data.startswith("membership|"))
async def settings(callback: CallbackQuery, db: Database, force_join: ForceJoinMiddleware,
                   state: FSMContext) -> None:
    await callback.answer()
    action = (callback.data or "").split("|", 1)[1]
    if action == "edit":
        await state.set_state(Membership.channels)
        await show(callback, "کانال‌ها را با کاما جدا کنید. نمونه\n"
                   "<code>@public_channel,-1001234567890|https://t.me/+InviteLink</code>\n"
                   "تا پنج کانال. برای خاموش‌کردن <code>off</code> را بفرستید.",
                   InlineKeyboardMarkup(inline_keyboard=[[button("🔙 بازگشت", "membership|home")]]))
        return
    await state.clear()
    if action == "groups":
        value = await db.get_setting("membership:groups")
        await db.set_setting("membership:groups", "on" if value == "off" else "off")
    await show(callback, *(await view(force_join, db)))


@router.message(Membership.channels, F.text)
async def save_channels(message: Message, bot: Bot, db: Database, state: FSMContext,
                        force_join: ForceJoinMiddleware) -> None:
    raw = message.text.strip()
    channels = () if raw.casefold() == "off" else _parse_channels(raw)
    if len(channels) > 5 or any(
        not re.fullmatch(r"@[A-Za-z0-9_]{4,32}|-100[0-9]{5,15}", channel.chat_id)
        or not re.fullmatch(r"https://t\.me/(?:[A-Za-z0-9_]+|\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+)",
                            channel.link)
        or (channel.chat_id.startswith("-") and channel.link == f"https://t.me/{channel.chat_id}")
        for channel in channels
    ):
        await message.answer("شناسه یا لینک دعوت معتبر نیست. حداکثر پنج کانال مجاز است.")
        return
    try:
        for channel in channels:
            target = int(channel.chat_id) if channel.chat_id.startswith("-") else channel.chat_id
            chat = await bot.get_chat(target)
            member = await bot.get_chat_member(target, bot.id)
            if chat.type != "channel" or member.status not in {"administrator", "creator"}:
                await message.answer("ربات باید مدیر همهٔ کانال‌های تنظیم‌شده باشد.")
                return
    except TelegramAPIError:
        await message.answer("دسترسی ربات به یکی از کانال‌ها تأیید نشد.")
        return
    await db.set_setting("membership:channels", json.dumps([asdict(channel) for channel in channels]))
    await state.clear()
    await show(message, *(await view(force_join, db)))
