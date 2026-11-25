"""Talk to the configured live radio in the same Telegram chat or channel."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from ..config import Config
from ..database import Database
from ..platforms import Platform, cache_key, detect_platform, expand_short_link, extract_url, youtube_id
from ..services.downloader import Downloader, Job
from ..services.media import DownloadError
from ..services.music import MusicCatalog, is_music_collection
from ..services.radio import Radio
from ..ui import Btn, Design
from ..utils import TTLStore, fa, format_duration, truncate

router = Router(name="radio")
panels = TTLStore(ttl=86400)


async def allowed(user: int, chat: int, bot: Bot, db: Database, config: Config) -> bool:
    if await db.is_admin(user, config):
        return True
    if await db.get_setting("feature:radio_public") != "on":
        return False
    try:
        member = await bot.get_chat_member(chat, user)
        return member.status in {"administrator", "creator"}
    except TelegramAPIError:
        return False


def view(design: Design, token: str, radio: Radio, chat: int):
    station = radio.stations[chat]
    current = station.current
    text = design.text(
        "radio_panel", count=fa(len(station.queue)), elapsed=format_duration(station.seconds),
        current=truncate(current.spotify.search_query if current and current.spotify
                         else current.url if current else "—", 120),
    )
    if station.error:
        text += "\n" + design.text("radio_error")
    prefix = f"radio|{token}|"
    buttons = {key: Btn(callback=prefix + key) for key in ("start", "skip", "stop", "refresh")}
    key = "resume" if station.paused else "pause"
    buttons[key] = Btn(callback=prefix + key)
    return text, design.keyboard("radio", buttons)


@router.message(Command("radio", "radio_add"))
async def command_radio(message: Message, command: CommandObject, bot: Bot, radio: Radio,
                        db: Database, config: Config, design: Design, downloader: Downloader) -> None:
    panel_chat, user = message.chat.id, message.from_user
    chat = panel_chat
    args = (command.args or "").strip()
    if not user or user.is_bot:
        return
    if message.chat.type == ChatType.PRIVATE:
        target, _, args = args.partition(" ")
        if not target.startswith("-") or not target[1:].isdigit():
            await message.reply(design.text("radio_private_usage"))
            return
        chat = int(target)
    if not await allowed(user.id, chat, bot, db, config):
        return
    if chat not in radio.stations:
        await message.reply(design.text("radio_setup"))
        return
    if command.command == "radio_add":
        url = extract_url(args)
        platform = detect_platform(url) if url else None
        station = radio.stations[chat]
        try:
            if platform not in {Platform.YOUTUBE, Platform.SOUNDCLOUD, Platform.SPOTIFY, Platform.DEEZER}:
                raise DownloadError("radio_usage")
            url = await expand_short_link(url, config.proxy_for(platform.value))
            if detect_platform(url) != platform:
                raise DownloadError("radio_usage")
            if platform is Platform.YOUTUBE and youtube_id(url):
                jobs = [Job(platform, url, cache_key(platform, url, "a"), audio=True)]
            elif is_music_collection(platform, url):
                async with downloader.semaphore:
                    collection = await MusicCatalog(downloader).collection(url)
                jobs = [choice.job for choice in collection.choices if choice.job][:50]
            else:
                async with downloader.semaphore:
                    jobs = (await downloader.plan(platform, url)).jobs
            if len(jobs) + len(station.queue) > 100:
                raise DownloadError("radio_full")
            if not jobs:
                raise DownloadError("music_empty")
            station.queue.extend(jobs)
        except DownloadError as exc:
            await message.reply(design.text(exc.key, **exc.params))
            return
    token = panels.put((panel_chat, message.message_thread_id, chat))
    text, markup = view(design, token, radio, chat)
    await message.reply(text, reply_markup=markup)


@router.callback_query(F.data.startswith("radio|"))
async def radio_control(callback: CallbackQuery, bot: Bot, config: Config, db: Database,
                        design: Design, radio: Radio) -> None:
    parts = (callback.data or "").split("|")
    message = callback.message
    if len(parts) != 3 or not isinstance(message, Message):
        await callback.answer()
        return
    _, token, action = parts
    panel = panels.get(token)
    if not panel or panel[:2] != (message.chat.id, message.message_thread_id) or panel[2] not in radio.stations:
        await callback.answer(design.text("yt_expired"), show_alert=True)
        return
    chat = panel[2]
    if not await allowed(callback.from_user.id, chat, bot, db, config):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return
    await callback.answer()
    station = radio.stations[chat]
    if action == "start":
        radio.start(chat)
    elif action == "skip":
        station.skip = True
    elif action in {"pause", "resume"}:
        station.paused = action == "pause"
    elif action == "stop":
        await radio.stop(chat)
    text, markup = view(design, token, radio, chat)
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramAPIError:
        pass
