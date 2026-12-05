"""Talk to the configured live radio in the same Telegram chat or channel."""
from __future__ import annotations

import asyncio
from contextlib import suppress

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..platforms import Platform, cache_key, detect_platform, expand_short_link, extract_url, youtube_id
from ..services.downloader import Downloader, Job
from ..services.media import DownloadError
from ..services.music import MusicCatalog, is_music_collection
from ..services.radio import MODES, Radio, valid_target
from ..ui import Btn, Design
from ..utils import TTLStore, fa, format_duration, truncate

from .admin import button

router = Router(name="radio")
panels = TTLStore(ttl=86400)
tracks = TTLStore(ttl=86400)
open_panels: dict[tuple[int, int | None, int], tuple[str, int, str]] = {}
MODE_LABELS = {"normal": "🔄 عادی", "repeat_all": "🔁 تکرار صف",
               "repeat_one": "🔂 تکرار آهنگ", "shuffle": "🔀 تصادفی"}


class RadioSetup(StatesGroup):
    address = State()


async def may_configure(user: int, chat: int, bot: Bot, db: Database, config: Config) -> bool:
    if await db.is_admin(user, config):
        return True
    try:
        member = await bot.get_chat_member(chat, user)
        return member.status in {"administrator", "creator"}
    except TelegramAPIError:
        return False


async def allowed(user: int, chat: int, bot: Bot, db: Database, config: Config) -> bool:
    if await db.get_setting("feature:radio") == "off":
        return False
    if chat < 0 and await db.get_setting("feature:groups") == "off":
        return False
    if await db.is_admin(user, config):
        return True
    access = await db.get_setting("feature:radio_access")
    if access == "everyone":
        try:
            member = await bot.get_chat_member(chat, user)
            return member.status not in {"left", "kicked"} and getattr(member, "is_member", True)
        except TelegramAPIError:
            return False
    return (access == "chat" or (access is None and await db.get_setting("feature:radio_public") == "on")
            ) and await may_configure(user, chat, bot, db, config)

def view(design: Design, token: str, radio: Radio, chat: int):
    station = radio.stations[chat]
    current = station.current
    text = design.text(
        "radio_panel", count=fa(len(station.queue)), elapsed=format_duration(station.seconds),
        current=truncate(current.spotify.search_query if current and current.spotify
                         else current.url if current else "—", 120),
    )
    text += "\n" + design.text("radio_mode", mode=MODE_LABELS[station.mode])
    if station.error:
        text += "\n" + design.text("radio_error")
    prefix = f"radio|{token}|"
    buttons = {key: Btn(callback=prefix + key) for key in ("start", "skip", "stop", "refresh")}
    key = "resume" if station.paused else "pause"
    buttons[key] = Btn(callback=prefix + key)
    keyboard = design.keyboard("radio", buttons)
    rows = list(keyboard.inline_keyboard) if keyboard else []
    rows.append([button(design.text("radio_btn_mode"), prefix + "mode"),
                 button(design.text("radio_btn_previous"), prefix + "previous"),
                 button(design.text("radio_btn_clear"), prefix + "clear")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("radio", "radio_add"))
async def command_radio(message: Message, command: CommandObject, bot: Bot, radio: Radio,
                        db: Database, config: Config, design: Design, downloader: Downloader) -> None:
    chat, user = message.chat.id, message.from_user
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
            if not jobs:
                raise DownloadError("music_empty")
            if not radio.add(chat, jobs):
                raise DownloadError("radio_full")
        except DownloadError as exc:
            await message.reply(design.text(exc.key, **exc.params))
            return
    await open_panel(message, bot, design, radio, chat)


async def open_panel(message: Message, bot: Bot, design: Design, radio: Radio, chat: int) -> None:
    panel = await message.reply(design.text("radio_open"))
    token = panels.put((message.chat.id, message.message_thread_id, chat, panel.message_id))
    text, markup = view(design, token, radio, chat)
    await panel.edit_text(text, reply_markup=markup)
    key = (message.chat.id, message.message_thread_id, chat)
    old = open_panels.get(key)
    open_panels[key] = (token, panel.message_id, text)
    if old:
        panels.pop(old[0])
        with suppress(TelegramAPIError):
            await bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=old[1])



async def playback_button(message: Message, job: Job, db: Database, design: Design,
                          radio: Radio | None) -> InlineKeyboardButton | None:
    if not radio or message.chat.id not in radio.stations or await db.get_setting("feature:radio") == "off":
        return None
    token = tracks.put((message.chat.id, message.message_id, message.message_thread_id, job))
    return button(design.text("radio_play"), f"radioadd|{token}")


@router.callback_query(F.data.startswith("radioadd|"))
async def play_track(callback: CallbackQuery, bot: Bot, design: Design, radio: Radio,
                     config: Config, db: Database) -> None:
    token = (callback.data or "").split("|", 1)[1]
    track = tracks.get(token)
    message = callback.message
    if not track or not isinstance(message, Message) or (
        message.chat.id, message.message_id, message.message_thread_id
    ) != track[:3]:
        await callback.answer(design.text("yt_expired"), show_alert=True)
        return
    if message.chat.id not in radio.stations or not await allowed(
        callback.from_user.id, message.chat.id, bot, db, config
    ):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return
    if not radio.add(message.chat.id, [track[3]]):
        await callback.answer(design.text("radio_full"), show_alert=True)
        return
    tracks.pop(token)
    await callback.answer()
    await open_panel(message, bot, design, radio, message.chat.id)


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
    if not panel or panel[:2] != (message.chat.id, message.message_thread_id) or panel[2] not in radio.stations or panel[3] != message.message_id:
        await callback.answer(design.text("yt_expired"), show_alert=True)
        return
    chat = panel[2]
    if not await allowed(callback.from_user.id, chat, bot, db, config):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return
    if action in {"clear", "start", "stop"} and not await may_configure(callback.from_user.id, chat, bot, db, config):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return
    await callback.answer()
    station = radio.stations[chat]
    if action == "start":
        await radio.set_live(chat, True)
    elif action == "skip":
        station.skip = True
    elif action in {"pause", "resume"}:
        station.paused = action == "pause"
    elif action == "stop":
        await radio.set_live(chat, False)
    elif action == "mode":
        station.mode = MODES[(MODES.index(station.mode) + 1) % len(MODES)]
        station.on_change()
    elif action == "previous":
        if station.history:
            station.next_job = station.history.pop()
        else:
            station.next_job = station.current
        station.skip = bool(station.next_job)
    elif action == "clear":
        station.queue.clear()
        station.next_job = None
        station.on_change()
    text, markup = view(design, token, radio, chat)
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramAPIError:
        pass


@router.message(Command("radio_setup"), F.chat.type == ChatType.PRIVATE)
async def radio_setup(message: Message, command: CommandObject, bot: Bot, config: Config,
                      db: Database, radio: Radio, state: FSMContext, design: Design) -> None:
    raw = (command.args or "").strip()
    if not raw.startswith("-") or not raw[1:].isascii() or not raw[1:].isdigit() or len(raw) > 16:
        await message.answer(design.text("radio_setup_usage"))
        return
    chat = int(raw)
    if chat not in radio.seen and chat not in radio.stations:
        await message.answer(design.text("radio_setup_unseen"))
        return
    if not message.from_user or not await may_configure(message.from_user.id, chat, bot, db, config):
        return
    await state.set_state(RadioSetup.address)
    await state.update_data(radio_chat=chat)
    await message.answer(design.text("radio_setup_prompt"))


@router.message(Command("radio_cancel"), StateFilter(RadioSetup.address))
async def cancel_setup(message: Message, state: FSMContext, design: Design) -> None:
    await state.clear()
    await message.answer(design.text("cancelled"))


@router.message(StateFilter(RadioSetup.address), F.chat.type == ChatType.PRIVATE, F.text & ~F.text.startswith("/"))
async def save_radio(message: Message, bot: Bot, config: Config, db: Database, radio: Radio,
                     state: FSMContext, design: Design) -> None:
    chat = (await state.get_data()).get("radio_chat")
    if not message.from_user or not chat or not await may_configure(message.from_user.id, chat, bot, db, config):
        await state.clear()
        return
    try:
        await message.delete()
    except TelegramAPIError:
        await message.answer(design.text("radio_setup_delete"))
        return
    parts = message.text.split()
    if len(parts) == 1:
        address = parts[0]
    elif len(parts) == 2:
        address = parts[0].rstrip("/") + "/" + parts[1]
    else:
        address = ""
    if len(address) > 512 or not valid_target(address):
        await message.answer(design.text("radio_setup_invalid"))
        return
    try:
        await radio.stop(chat)
        radio.configure(chat, address)
    except (OSError, ValueError):
        await message.answer(design.text("radio_setup_invalid"))
        return
    await state.clear()
    if radio.stations[chat].live and radio.stations[chat].queue:
        radio.start(chat)
    await message.answer(design.text("radio_setup_done", chat=chat))


async def refresh_panels(bot: Bot, radio: Radio, design: Design, db: Database) -> None:
    while True:
        enabled = await db.get_setting("feature:radio") != "off"
        for key, (token, message, previous) in list(open_panels.items()):
            chat, _, target = key
            if not enabled or not panels.get(token) or target not in radio.stations:
                open_panels.pop(key, None)
                continue
            text, markup = view(design, token, radio, target)
            if text == previous:
                continue
            try:
                await bot.edit_message_text(text, chat_id=chat, message_id=message, reply_markup=markup,
                                            request_timeout=5)
            except TelegramAPIError as err:
                if "not found" in str(err):
                    open_panels.pop(key, None)
            else:
                if key in open_panels and open_panels[key][0] == token:
                    open_panels[key] = (token, message, text)
        await asyncio.sleep(4)
