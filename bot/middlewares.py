"""Middlewares: user tracking/ban check and mandatory channel membership."""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import CallbackQuery, Message, TelegramObject

from .config import Channel, Config
from .database import Database
from .ui import Design
from .ui.menus import join_keyboard
from .ui.screens import send_screen

log = logging.getLogger(__name__)

Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]


class UserMiddleware(BaseMiddleware):
    """Saves users to the database (at most once a minute each) and drops banned users."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._seen: dict[int, float] = {}

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user = data.get("event_from_user")
        if user is None or user.is_bot:
            return await handler(event, data)

        now = time.monotonic()
        if now - self._seen.get(user.id, 0) > 60:
            self._seen[user.id] = now
            await self.db.touch_user(user.id, user.username, user.first_name)

        if await self.db.is_banned(user.id):
            design: Design = data["design"]
            if isinstance(event, Message) and event.chat.type == ChatType.PRIVATE:
                await send_screen(data["bot"], event.chat.id, design, "banned")
            elif isinstance(event, CallbackQuery):
                await event.answer()
            return None
        return await handler(event, data)


class ForceJoinMiddleware(BaseMiddleware):
    """Blocks the bot until the user has joined every channel in FORCE_JOIN_CHANNELS."""

    OK_STATUSES = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR,
                   ChatMemberStatus.CREATOR}
    CACHE_SECONDS = 60

    def __init__(self, config: Config, db: Database) -> None:
        self.config = config
        self.db = db
        self._ok_until: dict[tuple, float] = {}
        self._retry_after = 0.0

    async def channels(self) -> tuple[Channel, ...]:
        saved = await self.db.get_setting("membership:channels")
        if saved is None:
            return self.config.force_join_channels
        return tuple(Channel(**channel) for channel in json.loads(saved))

    async def is_member(self, bot: Bot, user_id: int, *, use_cache: bool = True,
                        group: int | None = None) -> bool:
        channels = await self.channels()
        if not channels or await self.db.is_admin(user_id, self.config):
            return True
        now = time.monotonic()
        key = (user_id, group, channels)
        if use_cache and self._ok_until.get(key, 0) > now:
            return True
        if now < self._retry_after:
            return False

        async def belongs(person: int) -> bool:
            for channel in channels:
                chat = int(channel.chat_id) if channel.chat_id.lstrip("-").isdigit() else channel.chat_id
                member = await bot.get_chat_member(chat, person)
                if member.status not in self.OK_STATUSES and not (
                    member.status == ChatMemberStatus.RESTRICTED and getattr(member, "is_member", False)
                ):
                    return False
            return True

        try:
            joined = await belongs(user_id)
            if not joined and group is not None and await self.db.get_setting("membership:groups") != "off":
                administrators = await bot.get_chat_administrators(group)
                for member in [m for m in administrators if not m.user.is_bot][:10]:
                    if await belongs(member.user.id):
                        joined = True
                        break
        except TelegramRetryAfter as exc:
            self._retry_after = now + exc.retry_after
            return False
        except TelegramAPIError:
            return False
        if joined:
            if len(self._ok_until) >= 2048:
                self._ok_until = {k: until for k, until in self._ok_until.items() if until > now}
                if len(self._ok_until) >= 2048:
                    self._ok_until.clear()
            self._ok_until[key] = now + self.CACHE_SECONDS
        return joined

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user = data.get("event_from_user")
        bot: Bot = data["bot"]
        if user is None or user.is_bot:
            return await handler(event, data)
        if isinstance(event, CallbackQuery) and event.data == "check_join":
            return await handler(event, data)
        chat = data.get("event_chat")
        group = chat.id if chat and chat.type in {ChatType.GROUP, ChatType.SUPERGROUP} else None
        if group is not None:
            if await self.db.get_setting("feature:groups") == "off":
                return await handler(event, data)
            if isinstance(event, Message):
                from .platforms import detect_platform, extract_url
                text = event.text or event.caption or ""
                command = text.split(maxsplit=1)[0].casefold() if text else ""
                valid = {"download", "music", "spotify", "checker", "youtube_checker", "yt_checker",
                         "insta_checker", "insta", "radio", "radio_add"}
                is_command = command.startswith("/")
                target, _, alias = command.lstrip("/").partition("@")
                if is_command and (target not in valid or alias not in {"", data.get("bot_username", "").casefold()}):
                    return await handler(event, data)
                url = extract_url(text)
                if not is_command and (url is None or detect_platform(url) is None):
                    return await handler(event, data)

        if await self.is_member(bot, user.id, group=group):
            return await handler(event, data)

        design: Design = data["design"]
        markup = join_keyboard(design, await self.channels())
        if isinstance(event, CallbackQuery):
            await event.answer(design.text("join_not_yet"), show_alert=True)
        elif isinstance(event, Message):
            await send_screen(bot, event.chat.id, design, "join_required", keyboard=markup,
                              reply_to=event.message_id, thread_id=event.message_thread_id)
        return None
