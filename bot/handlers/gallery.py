"""Shared gallery delivery preferences and persistent Telegram carousels."""
from __future__ import annotations

import asyncio
import errno
import secrets
import shutil
import time

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           InputMediaPhoto, InputMediaVideo, Message, ReplyParameters)

from ..database import Database
from ..platforms import Platform
from ..progress import StatusMessage
from ..sender import cache_entry, from_cache, from_files, send_single
from ..services.articles import publish_article
from ..services.downloader import Downloader, Job
from ..services.media import MediaFile
from ..ui import Btn, Design
from ..ui.menus import media_keyboard
from ..utils import truncate

router = Router(name="gallery")

GALLERY_MODES = ("album", "slides", "article")
_BUSY: set[str] = set()


async def gallery_mode(db: Database, platform: Platform) -> str:
    return await db.get_setting(f"gallery:{platform.value}:mode") or (
        "slides" if platform in {Platform.TIKTOK, Platform.TWITTER} else "album"
    )


async def gallery_buttons(db: Database, design: Design, platform: str, source: str,
                          **buttons: Btn):
    if await db.get_setting(f"gallery:{platform}:source") == "on":
        buttons["source"] = Btn(url=source)
    return design.keyboard("youtube_posts" if platform == "youtube" else platform, buttons) or (
        None if "previous" in buttons or "next" in buttons else media_keyboard(design)
    )


async def slide_buttons(db: Database, design: Design, state: dict, token: str, index: int):
    prefix = f"sl|{token}|{state['revision']}|"
    buttons = {}
    if index:
        buttons["previous"] = Btn(callback=prefix + "-1")
    if index + 1 < len(state["items"]):
        buttons["next"] = Btn(callback=prefix + "1")
    markup = await gallery_buttons(db, design, state["platform"], state["source"], **buttons)
    rows = list(markup.inline_keyboard) if markup else []
    visible = {button.callback_data for row in rows for button in row}
    missing = [
        InlineKeyboardButton(text="⏮️" if key == "previous" else "⏭️", callback_data=btn.callback)
        for key, btn in buttons.items() if btn.callback not in visible
    ]
    if missing:
        rows.append(missing)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def gallery_caption(design: Design, job: Job, item: MediaFile, username: str,
                    fallback: str) -> str:
    if not item.description:
        return fallback
    return design.text(f"{job.platform.value}_description", title=truncate(item.title or "", 160),
                       description=truncate(item.description, 680), bot=username)


async def deliver_gallery(
    db: Database, downloader: Downloader, job: Job, files: list[MediaFile],
    mode: str, status: StatusMessage, user_id: int, reply_to: int | None,
    title: str | None, caption: str, username: str,
) -> bool:
    if len(files) < 2:
        return False
    if mode not in {"article", "slides"} or any(f.kind not in {"photo", "video"} for f in files):
        return False
    bot, design, chat_id = status.bot, status.design, status.chat_id
    if mode == "article":
        await status.show("publishing")
        address = await publish_article(files, title or "",
                                        next((f.description for f in files if f.description), ""),
                                        downloader.config.proxy_for(job.platform.value))
        markup = design.keyboard(job.platform.value, {"article": Btn(url=address)})
        await status.show("published", markup, suffix=f"\n{address}")
        status.keep = True
        return True

    token = secrets.token_urlsafe(9)
    root = downloader.gallery_root / token
    root.mkdir(mode=0o700)
    state = {
        "platform": job.platform.value, "source": job.url, "owner": user_id, "chat": chat_id,
        "thread": status.thread_id, "index": 0, "revision": 0, "items": [],
        "checker": bool(job.cookies_service and job.cookies_service.endswith("_checker")),
    }
    saved = False
    try:
        for index, item in enumerate(files):
            name = f"{index}{item.path.suffix}"
            entry = {"name": name, "kind": item.kind,
                     "caption": gallery_caption(design, job, item, username, caption)
                     if item.description else caption}
            try:
                (root / name).hardlink_to(item.path)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                await asyncio.to_thread(shutil.copyfile, item.path, root / name)
            state["items"].append(entry)
        markup = await slide_buttons(db, design, state, token, 0)
        message = await send_single(bot, chat_id, from_files([files[0]])[0],
                                    state["items"][0]["caption"],
                                    ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
                                    if reply_to else None, markup, status.thread_id)
        state["message"] = message.message_id
        uploaded = cache_entry(message)
        if uploaded:
            state["items"][0].update(uploaded)
        await db.gallery_set(token, state, time.time() + 86400)
        saved = True
        if uploaded:
            (root / state["items"][0]["name"]).unlink(missing_ok=True)
        return True
    finally:
        if not saved:
            downloader.cleanup(root)


@router.callback_query(F.data.startswith("sl|"))
async def turn_slide(callback: CallbackQuery, db: Database, design: Design,
                     downloader: Downloader) -> None:
    parts = (callback.data or "").split("|")
    if len(parts) != 4 or parts[3] not in {"-1", "1"}:
        await callback.answer()
        return
    _, token, revision, direction = parts
    message = callback.message
    if not isinstance(message, Message) or token in _BUSY:
        await callback.answer()
        return
    _BUSY.add(token)
    try:
        record = await db.gallery_get(token)
        if not record or record[1] <= time.time():
            await callback.answer(design.text("yt_expired"), show_alert=True)
            return
        state, expiry = record
        if (state["owner"], state["chat"], state["message"]) != (
            callback.from_user.id, message.chat.id, message.message_id
        ) or (message.message_thread_id is not None and message.message_thread_id != state["thread"]):
            await callback.answer(design.text("yt_not_yours"), show_alert=True)
            return
        if state["platform"] == "youtube" and await db.get_setting(
            "feature:checkers" if state.get("checker") else "feature:youtube_posts"
        ) != "on":
            await callback.answer()
            return
        if message.chat.type != "private" and await db.get_setting("feature:groups") == "off":
            await callback.answer()
            return
        index = state["index"] + int(direction)
        if str(state["revision"]) != revision or not 0 <= index < len(state["items"]):
            await callback.answer()
            return
        item = state["items"][index]
        path = downloader.gallery_root / token / item["name"]
        if not item.get("file_id") and not path.is_file():
            await callback.answer(design.text(f"{state['platform']}_page_expired"), show_alert=True)
            return
        await callback.answer()
        outgoing = from_cache([item])[0] if item.get("file_id") else from_files([
            MediaFile(path, item["kind"]),
        ])[0]
        media_cls = InputMediaPhoto if item["kind"] == "photo" else InputMediaVideo
        state["revision"] += 1
        markup = await slide_buttons(db, design, state, token, index)
        try:
            async with downloader.semaphore:
                edited = await message.edit_media(
                    media_cls(media=outgoing.media, caption=item["caption"], parse_mode="HTML"),
                    reply_markup=markup,
                )
        except TelegramAPIError:
            return
        uploaded = cache_entry(edited) if isinstance(edited, Message) else None
        if uploaded:
            item.update(uploaded)
        state["index"] = index
        await db.gallery_set(token, state, expiry)
        if uploaded:
            path.unlink(missing_ok=True)
    finally:
        _BUSY.discard(token)
