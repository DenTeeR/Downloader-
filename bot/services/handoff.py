"""One-time owner-bound delivery of prepared media through a second Telegram bot."""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
import time
from contextlib import suppress

from aiogram import Bot, Dispatcher
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..middlewares import ForceJoinMiddleware
from ..progress import StatusMessage
from ..sender import from_files, send_single
from .adult import adult_allowed
from .media import MediaFile

KEY = re.compile(r"[a-zA-Z0-9_-]{16}")


class AdultHandoff:
    def __init__(self, bot: Bot, main_bot: Bot, username: str, db: Database, config: Config,
                 force_join: ForceJoinMiddleware) -> None:
        self.bot, self.username, self.db, self.config = bot, username, db, config
        self.force_join = force_join
        self.main_bot = main_bot
        self.root = config.database_path.parent / "handoffs"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.dispatcher = Dispatcher()
        self.dispatcher.message.register(self.claim, CommandStart(deep_link=True))

    async def offer(self, file: MediaFile, status: StatusMessage, owner: int, service: str,
                    caption: str, spoiler: bool, deletion: int) -> None:
        token = secrets.token_urlsafe(12)
        directory = self.root / token
        directory.mkdir(mode=0o700)
        target = directory / file.path.name
        try:
            shutil.move(file.path, target)
            if file.thumbnail and file.thumbnail.is_file():
                shutil.copyfile(file.thumbnail, directory / "cover.jpg")
            ttl = int(await self.db.get_setting("adult:handoff_delay") or 120)
            await self.db.db.execute(
                "INSERT INTO adult_handoffs(token,owner,chat,message,payload,expires) VALUES (?,?,?,?,?,?)",
                (token, owner, status.chat_id, status.message_id, json.dumps({
                    "file": target.name, "kind": file.kind, "title": file.title, "duration": file.duration,
                    "width": file.width, "height": file.height, "caption": caption, "service": service,
                    "is_caption": status.is_caption, "deletion": deletion, "spoiler": spoiler,
                }), time.time() + ttl),
            )
            await self.db.db.commit()
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        text = f"فایل آماده است. تا {ttl} ثانیه در ربات دوم قابل دریافت است."
        await status.set(text, InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="دریافت در پی‌وی", url=f"https://t.me/{self.username}?start={token}",
        )]]))
        status.keep = True

    async def claim(self, message: Message, command: CommandObject) -> None:
        token = command.args or ""
        if message.chat.type != ChatType.PRIVATE or not message.from_user or not KEY.fullmatch(token):
            return
        owner = message.from_user.id
        async with self.db.db.execute(
            "SELECT chat,message,payload FROM adult_handoffs WHERE token=? AND owner=? AND state='pending' AND expires>?",
            (token, owner, time.time()),
        ) as cur:
            row = await cur.fetchone()
        if row:
            chat, source_message, raw = row
            data = json.loads(raw)
            if await self.db.get_setting("adult:handoff") != "on" or not await adult_allowed(
                self.db, self.config, data["service"], owner, chat
            ) or (chat < 0 and await self.db.get_setting("feature:groups") == "off") or (
                await self.db.is_banned(owner)
            ) or not await self.force_join.is_member(
                self.main_bot, owner, group=chat if chat < 0 else None
            ):
                row = None
        if not row:
            await message.answer("لینک منقضی شده یا به حساب شما تعلق ندارد.")
            return
        reservation = await self.db.db.execute(
            "UPDATE adult_handoffs SET state='sending' WHERE token=? AND state='pending' AND expires>?",
            (token, time.time()),
        )
        await self.db.db.commit()
        if not reservation.rowcount:
            await message.answer("این لینک قبلاً استفاده شده یا منقضی شده است.")
            return
        directory = self.root / token
        cover = directory / "cover.jpg"
        delivered = False
        try:
            file = MediaFile(directory / data["file"], data["kind"], title=data["title"],
                             duration=data["duration"], width=data["width"], height=data["height"],
                             thumbnail=cover if cover.is_file() else None)
            item = from_files([file], video_cover=True)[0]
            item.spoiler = data["spoiler"]
            sent = await send_single(self.bot, message.chat.id, item, data["caption"], None)
            delivered = True
            if data["deletion"]:
                await self.db.schedule_delete(sent.chat.id, sent.message_id, time.time() + data["deletion"],
                                              bot_id=self.bot.id)
        except (OSError, TelegramAPIError):
            await message.answer("تحویل فایل تأیید نشد. برای تلاش دوباره از ربات اصلی لینک تازه بگیرید.")
        finally:
            await self.db.db.execute("UPDATE adult_handoffs SET state=?,expires=0 WHERE token=?",
                                     ("used" if delivered else "failed", token))
            await self.db.db.commit()
            shutil.rmtree(directory, ignore_errors=True)

    async def clean(self, *, startup: bool = False) -> None:
        if startup:
            await self.db.db.execute("UPDATE adult_handoffs SET expires=0,state='failed' WHERE state='sending'")
            await self.db.db.commit()
        while True:
            async with self.db.db.execute(
                "SELECT token,chat,message,payload,state FROM adult_handoffs WHERE expires<=? AND state!='sending'",
                (time.time(),),
            ) as cur:
                rows = await cur.fetchall()
            for token, chat, source, payload, state in rows:
                await self.db.db.execute("DELETE FROM adult_handoffs WHERE token=?", (token,))
                await self.db.db.commit()
                shutil.rmtree(self.root / token, ignore_errors=True)
                data = json.loads(payload)
                text = {"used": "فایل تحویل شد.", "failed": "تحویل فایل تأیید نشد."}.get(
                    state, "مهلت دریافت فایل تمام شد."
                )
                with suppress(TelegramAPIError, TimeoutError):
                    async with asyncio.timeout(7):
                        if data["is_caption"]:
                            await self.main_bot.edit_message_caption(chat_id=chat, message_id=source, caption=text)
                        else:
                            await self.main_bot.edit_message_text(text, chat_id=chat, message_id=source)
            if startup:
                for folder in self.root.iterdir():
                    if not KEY.fullmatch(folder.name) or not folder.is_dir():
                        continue
                    async with self.db.db.execute("SELECT 1 FROM adult_handoffs WHERE token=?", (folder.name,)) as cur:
                        if not await cur.fetchone():
                            shutil.rmtree(folder, ignore_errors=True)
                startup = False
            await asyncio.sleep(5)

    async def poll(self) -> None:
        await self.dispatcher.start_polling(self.bot, handle_signals=False, close_bot_session=False,
                                            allowed_updates=["message"])
