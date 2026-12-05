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
                      keyboard: InlineKeyboardMarkup | None,
                      extra: InlineKeyboardButton | None = None) -> None:
    if not message.audio:
        return
    row = [extra] if extra else []
    if (await bot.me()).supports_inline_queries:
        token = secrets.token_urlsafe(12)
        await db.save_share(token, message.audio.file_id, time.time() + 90 * 86400)
        row.append(InlineKeyboardButton(
            text=design.text("music_share"), switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(
                query=f"s:{token}", allow_user_chats=True, allow_group_chats=True,
            ),
        ))
    if not row:
        return
    rows = list(keyboard.inline_keyboard) if keyboard else []
    rows.append(row)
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
