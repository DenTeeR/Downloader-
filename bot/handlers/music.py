"""Music search, collection navigation, selection, and batch delivery."""
from __future__ import annotations

import asyncio
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, FSInputFile, InputMediaPhoto, Message

from ..config import Config
from ..database import Database
from ..progress import StatusMessage
from ..services.downloader import Downloader, Job, Plan
from ..services.media import DownloadError
from ..services.music import Catalog, MusicCatalog
from ..ui import Btn, Design
from ..utils import TTLStore, fa, truncate
from .download import active_users, react, report_error, run_plan
from .radio import allowed as radio_allowed, open_panel

router = Router(name="music")
PAGE_SIZE = 8
BATCH_LIMIT = 50


@dataclass
class Menu:
    catalog: Catalog
    owner: int
    chat: int
    message: int
    thread: int | None
    page: int = 0
    selected: set[int] | None = None
    parents: list[tuple[Catalog, int]] = field(default_factory=list)
    busy: bool = False
    photo: bool = False
    shown_cover: str | None = None
    batch_message: int | None = None
    stop: asyncio.Event | None = None
    pending: list[Job] = field(default_factory=list)
    pending_zip: bool = False
    radio: bool = False


menus: TTLStore[Menu] = TTLStore(ttl=86400)


def render(menu: Menu, token: str, design: Design):
    choices = menu.catalog.choices
    start = PAGE_SIZE * menu.page
    size = max(1, (len(choices) + PAGE_SIZE - 1) // PAGE_SIZE)
    text = design.text("music_menu", title=truncate(menu.catalog.title, 150),
                       page=fa(menu.page + 1), pages=fa(size))
    prefix = f"mm|{token}|"
    buttons = {"close": Btn(callback=prefix + "close")}
    if menu.page:
        buttons["previous"] = Btn(callback=prefix + "previous")
    if menu.page + 1 < size:
        buttons["next"] = Btn(callback=prefix + "next")
    if menu.parents:
        buttons["back"] = Btn(callback=prefix + "back")
    if menu.selected is not None:
        buttons["send"] = Btn(callback=prefix + "send", params={"count": fa(len(menu.selected))})
        buttons["cancel"] = Btn(callback=prefix + "cancel")
    elif menu.catalog.batch and sum(bool(choice.job) for choice in choices) > 1:
        buttons.update({action: Btn(callback=prefix + action) for action in ("all", "select", "zip")})
    if menu.radio and any(choice.job for choice in choices):
        if menu.selected:
            buttons["radio"] = Btn(callback=prefix + "radio")
        elif menu.selected is None:
            buttons["radio"] = Btn(callback=prefix + "radio")
    if menu.pending:
        buttons["continue"] = Btn(callback=prefix + "continue", params={"count": fa(len(menu.pending))})
    items = [
        Btn(callback=prefix + f"item{index}",
            params={"name": ("✅ " if menu.selected is not None and index in menu.selected else "") +
                    truncate(choice.title, 55)})
        for index, choice in enumerate(choices[start:start + PAGE_SIZE], start)
        if menu.selected is None or choice.job
    ]
    return text, design.keyboard("music", buttons, multi={"items": items})


async def show_catalog(status: StatusMessage, menu: Menu, token: str) -> None:
    text, keyboard = render(menu, token, status.design)
    cover = menu.catalog.cover
    if isinstance(cover, str) and cover != menu.shown_cover:
        parsed = urlsplit(cover)
        host = parsed.hostname or ""
        if parsed.scheme == "https" and not parsed.username and not parsed.password and (
            host == "i.scdn.co" or host.endswith((".sndcdn.com", ".dzcdn.net", ".mzstatic.com"))
        ):
            try:
                await status.bot.edit_message_media(
                    chat_id=menu.chat, message_id=menu.message, reply_markup=keyboard,
                    media=InputMediaPhoto(media=cover, caption=text, parse_mode="HTML"),
                )
                menu.photo = status.is_caption = True
                menu.shown_cover = cover
                return
            except TelegramAPIError:
                pass
    await status.set(text, keyboard)


async def open_catalog(status: StatusMessage, catalog: Catalog, owner: int, *, radio: bool = False) -> None:
    if not catalog.choices:
        await status.show("music_empty")
        return
    menu = Menu(catalog, owner, status.chat_id, status.message_id, status.thread_id, radio=radio)
    token = menus.put(menu)
    await show_catalog(status, menu, token)


@router.message(Command("music", "spotify"))
async def search_music(message: Message, command: CommandObject, bot: Bot, db: Database,
                       config: Config, design: Design, downloader: Downloader) -> None:
    if message.chat.type != ChatType.PRIVATE and await db.get_setting("feature:groups") == "off":
        return
    query = (command.args or "").strip()
    if not 2 <= len(query) <= 80:
        await message.reply(design.text("music_usage" if command.command == "music" else "spotify_usage"))
        return
    user = message.from_user
    if not user or user.is_bot:
        return
    if await db.has_pending_download(user.id) or user.id in active_users:
        await message.reply(design.text("busy"))
        return
    active_users.add(user.id)
    status = None
    try:
        status = await StatusMessage.create(bot, design, message.chat.id, message.message_id,
                                            "music_search", thread_id=message.message_thread_id)
        await react(message, db, music=True)
        async with downloader.semaphore:
            catalog = await MusicCatalog(downloader).search(query, artist=command.command == "spotify")
        await open_catalog(status, catalog, user.id, radio=bool(
            downloader.radio and message.chat.id in downloader.radio.stations
        ))
    except DownloadError as exc:
        await report_error(bot, config, status, exc, db=db)
    finally:
        active_users.discard(user.id)


def zip_packs(files: list[Path], directory: Path, max_size: int) -> list[Path]:
    packs = []
    group: list[Path] = []
    estimated = 4096

    def add_pack():
        pack = directory / f"music-{len(packs) + 1}.zip"
        with zipfile.ZipFile(pack, "w", compression=zipfile.ZIP_STORED) as archive:
            for index, file in enumerate(group, 1):
                archive.write(file, arcname=f"{index:02d}-{file.name}")
        packs.append(pack)

    for file in files:
        estimate = file.stat().st_size + 1024
        if estimate + 4096 > max_size:
            continue
        if group and estimated + estimate > max_size:
            add_pack()
            group = []
            estimated = 4096
        group.append(file)
        estimated += estimate
    if group:
        add_pack()
    return packs


async def send_zip(jobs: list[Job], status: StatusMessage, downloader: Downloader,
                   config: Config, db: Database, owner: int, stop: asyncio.Event) -> bool:
    directory = downloader.new_workdir()
    try:
        async def prepare(index: int, job: Job) -> Path | None:
            work = directory / str(index)
            work.mkdir()
            try:
                async with downloader.semaphore:
                    if stop.is_set():
                        return None
                    return (await downloader.run(job, work))[0].path
            except DownloadError:
                await db.log_download(owner, job.platform.value, job.url, False)
                return None

        await status.show("downloading")
        results = await asyncio.gather(*(prepare(index, job) for index, job in enumerate(jobs)))
        if stop.is_set():
            return False
        good = [path for path in results if path is not None]
        packs = await asyncio.to_thread(zip_packs, good, directory, config.max_file_size)
        if not packs:
            raise DownloadError("err_too_large_or_empty")
        if stop.is_set():
            return False
        status.controls = None
        await status.show("uploading")
        for pack in packs:
            await status.bot.send_document(status.chat_id, FSInputFile(pack),
                                           message_thread_id=status.thread_id)
        for job, result in zip(jobs, results, strict=True):
            if result and result.stat().st_size + 5120 <= config.max_file_size:
                await db.log_download(owner, job.platform.value, job.url, True)
        await status.delete()
        return True
    finally:
        downloader.cleanup(directory)


@router.callback_query(F.data.startswith("mm|"))
async def music_callback(callback: CallbackQuery, bot: Bot, config: Config, db: Database,
                         design: Design, downloader: Downloader, bot_username: str) -> None:
    parts = (callback.data or "").split("|")
    message = callback.message
    if len(parts) != 3 or not isinstance(message, Message):
        await callback.answer()
        return
    _, token, action = parts
    menu = menus.get(token)
    if not menu:
        await callback.answer(design.text("yt_expired"), show_alert=True)
        return
    expected = menu.batch_message if action == "stop" else menu.message
    if (callback.from_user.id, message.chat.id, message.message_id) != (menu.owner, menu.chat, expected) or (
        message.message_thread_id is not None and message.message_thread_id != menu.thread
    ):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return
    if message.chat.type != ChatType.PRIVATE and await db.get_setting("feature:groups") == "off":
        await callback.answer()
        return
    if action == "stop":
        if menu.stop and menu.busy:
            menu.stop.set()
        await callback.answer()
        return
    if await db.has_pending_download(menu.owner) or menu.busy or menu.owner in active_users:
        await callback.answer(design.text("busy_alert"), show_alert=True)
        return

    menu.busy = True
    active_users.add(menu.owner)
    status = StatusMessage(bot, design, menu.chat, menu.message, thread_id=menu.thread,
                           is_caption=menu.photo)
    try:
        await callback.answer()
        jobs = []
        use_zip = action == "zip"
        if action == "close":
            menus.pop(token)
            await status.delete()
            return
        if action in {"next", "previous"}:
            last = (len(menu.catalog.choices) - 1) // PAGE_SIZE
            menu.page = min(last, max(0, menu.page + (1 if action == "next" else -1)))
        elif action == "back" and menu.parents:
            menu.catalog, menu.page = menu.parents.pop()
            menu.selected = None
        elif action == "select" and menu.catalog.batch:
            menu.selected = set()
        elif action == "cancel":
            menu.selected = None
        elif action == "continue":
            jobs, use_zip = menu.pending, menu.pending_zip
        elif action == "radio" and menu.radio and downloader.radio and await radio_allowed(
            menu.owner, menu.chat, bot, db, config
        ):
            choices = (menu.catalog.choices[i] for i in sorted(menu.selected)) if menu.selected is not None else menu.catalog.choices
            jobs = [choice.job for choice in choices if choice.job][:BATCH_LIMIT]
            if jobs and downloader.radio.add(menu.chat, jobs):
                await open_panel(message, bot, design, downloader.radio, menu.chat)
            elif jobs:
                await status.show("radio_full")
            return
        elif action in {"send", "all", "zip"}:
            if action == "send":
                indices = sorted(menu.selected or ())
            elif menu.catalog.batch:
                indices = range(len(menu.catalog.choices))
            else:
                return
            jobs = [menu.catalog.choices[i].job for i in indices if menu.catalog.choices[i].job][:BATCH_LIMIT]
        elif action.startswith("item") and action[4:].isdigit():
            index = int(action[4:])
            if index >= len(menu.catalog.choices):
                return
            choice = menu.catalog.choices[index]
            if menu.selected is not None:
                if choice.job and index in menu.selected:
                    menu.selected.remove(index)
                elif choice.job and len(menu.selected) < BATCH_LIMIT:
                    menu.selected.add(index)
            elif choice.collection:
                await status.show("music_search")
                async with downloader.semaphore:
                    child = await MusicCatalog(downloader).collection(choice.collection)
                if child.choices:
                    menu.parents.append((menu.catalog, menu.page))
                    menu.catalog, menu.page = child, 0
                else:
                    await status.set(design.text("music_empty") + "\n\n" + render(menu, token, design)[0],
                                     render(menu, token, design)[1])
                    return
            elif choice.job:
                jobs = [choice.job]
        if not jobs:
            await show_catalog(status, menu, token)
            return
        # Keep the source menu available when the batch finishes or is stopped.
        menu.selected = None
        menu.pending = []
        await show_catalog(status, menu, token)
        status = await StatusMessage.create(bot, design, menu.chat, None, "checking",
                                            thread_id=menu.thread, service="spotify")
        menu.stop = asyncio.Event()
        menu.batch_message = status.message_id
        if len(jobs) > 1 or use_zip:
            status.controls = design.keyboard("music", {"stop": Btn(callback=f"mm|{token}|stop")})
        if use_zip:
            finished = len(jobs) if await send_zip(jobs, status, downloader, config, db,
                                                   menu.owner, menu.stop) else 0
        else:
            finished = await run_plan(Plan(menu.catalog.title, jobs), status, bot, menu.chat, None,
                                      menu.owner, config, db, design, downloader, bot_username, stop=menu.stop)
        if finished < len(jobs):
            menu.pending = jobs[finished:]
            menu.pending_zip = use_zip
            status.controls = None
            await status.show("music_stopped")
            original = StatusMessage(bot, design, menu.chat, menu.message, thread_id=menu.thread,
                                     is_caption=menu.photo)
            await show_catalog(original, menu, token)
    except DownloadError as exc:
        status.controls = None
        text, markup = render(menu, token, design)
        await report_error(bot, config, status, exc, suffix=f"\n\n{text}" if status.message_id == menu.message else "",
                           markup=markup if status.message_id == menu.message else None, db=db)
    finally:
        await status.stop()
        menu.stop = None
        menu.batch_message = None
        menu.busy = False
        active_users.discard(menu.owner)
