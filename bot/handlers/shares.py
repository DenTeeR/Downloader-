"""Share a delivered track using Telegram's inline cached-audio API."""
from __future__ import annotations

import secrets
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, InlineQuery, InlineQueryResultCachedAudio,
    Message, SwitchInlineQueryChosenChat,
)

from ..database import Database
from ..ui import Design

router = Router(name="shares")


async def offer_share(message: Message, bot: Bot, db: Database, design: Design,
                      keyboard: InlineKeyboardMarkup | None) -> None:
    if not message.audio:
        return
    bot_user = await bot.me()
    if not bot_user.supports_inline_queries:
        return
    token = secrets.token_urlsafe(12)
    await db.save_share(token, message.audio.file_id, time.time() + 90 * 86400)
    rows = list(keyboard.inline_keyboard) if keyboard else []
    rows.append([InlineKeyboardButton(
        text=design.text("music_share"), switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(
            query=f"s:{token}", allow_user_chats=True, allow_group_chats=True,
        ),
    )])
    try:
        await message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramAPIError:
        return


@router.inline_query(F.query.startswith("s:"))
async def share(query: InlineQuery, db: Database) -> None:
    token = query.query.removeprefix("s:")
    file_id = await db.read_share(token, time.time())
    results = [InlineQueryResultCachedAudio(id=token, audio_file_id=file_id)] if file_id else []
    await query.answer(results, cache_time=30, is_personal=True)
