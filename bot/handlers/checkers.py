"""Manage subscriptions and deliver new account posts in the original topic."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import suppress
from dataclasses import dataclass

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..config import Config
from ..database import Database
from ..middlewares import ForceJoinMiddleware
from ..platforms import Platform, cache_key
from ..progress import StatusMessage
from ..services.checkers import account, recent_instagram, recent_youtube
from ..services.downloader import Downloader, Job
from ..services.media import DownloadError
from ..services.youtube_posts import youtube_post_id
from ..ui import Design
from .admin import button
from .download import run_job, send_youtube_post, show_youtube_menu

router = Router(name="checkers")
log = logging.getLogger(__name__)
INTERVAL = 300
LABELS = {"instagram": "اینستاگرام", "youtube": "یوتیوب"}
TABS = {"youtube": {"videos", "shorts", "posts", "all"}, "instagram": {"posts", "stories", "all"}}
manual_scans: dict[tuple[int, str, str], float] = {}
KINDS = {"videos": "ویدیو", "shorts": "شورتس", "posts": "پست", "stories": "استوری", "all": "همه"}


@dataclass
class Subscription:
    id: int
    owner: int
    chat: int
    thread: int
    service: str
    account: str
    kind: str
    paused: int
    seen: str
    next_check: int
    revision: int


async def authorized(owner: int, chat: int, config: Config, db: Database, bot: Bot) -> bool:
    if chat < 0 and await db.get_setting("feature:groups") == "off":
        return False
    if await db.is_admin(owner, config):
        return True
    if await db.get_setting("feature:checker_public") != "on":
        return False
    if chat > 0:
        return chat == owner
    try:
        member = await bot.get_chat_member(chat, owner)
        return member.status in {"administrator", "creator"}
    except TelegramAPIError:
        return False


async def read_subscriptions(db: Database, where: str, *params) -> list[Subscription]:
    # Conditions are static strings from the calls in this module.
    async with db.db.execute("SELECT * FROM subscriptions WHERE " + where, params) as cursor:
        return [Subscription(*item) for item in await cursor.fetchall()]


@router.message(Command("checker", "youtube_checker", "yt_checker", "insta_checker"))
async def manage(message: Message, command: CommandObject, config: Config, db: Database,
                 bot: Bot, design: Design) -> None:
    user = message.from_user
    if not user or user.is_bot or not await authorized(user.id, message.chat.id, config, db, bot):
        return
    if await db.get_setting("feature:checkers") != "on":
        await message.reply(design.text("check_disabled"))
        return
    service = "instagram" if command.command == "insta_checker" else "youtube"
    params = (command.args or "").split()
    if not params or command.command == "checker":
        rows = []
        subscriptions = await read_subscriptions(db, "owner=? AND chat=? AND thread=? ORDER BY id LIMIT 25",
                                                 user.id, message.chat.id, message.message_thread_id or 0)
        lines = [design.text("check_help")]
        for sub in subscriptions:
            rows.append([button(f"{sub.account} · {KINDS.get(sub.kind, KINDS['posts'])}", f"check|{sub.id}|info"),
                         button("▶️" if sub.paused else "⏸️", f"check|{sub.id}|pause"),
                         button("🗑 حذف", f"check|{sub.id}|delete", "danger")])
        await message.reply("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
        return
    name = account(service, params[0])
    kind = params[1].lower() if len(params) == 2 else ("posts" if service == "instagram" else "videos")
    if not name or kind not in TABS[service] or len(params) > 2:
        await message.reply(design.text("check_help"))
        return
    thread = message.message_thread_id or 0
    async with db.db.execute(
        "SELECT COUNT(DISTINCT account) FROM subscriptions WHERE owner=? AND service=? AND account<>?",
        (user.id, service, name)
    ) as cursor:
        total = (await cursor.fetchone())[0]
    if user.id not in config.admin_ids and total >= (25 if await db.is_admin(user.id, config) else 3):
        await message.reply(design.text("check_limit"))
        return
    await db.db.execute(
        "INSERT INTO subscriptions (owner,chat,thread,service,account,kind) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(owner,chat,thread,service,account) DO UPDATE SET "
        "kind=excluded.kind, seen='', next_check=0, paused=0, revision=revision+1",
        (user.id, message.chat.id, thread, service, name, kind),
    )
    await db.db.commit()
    await message.reply(design.text("check_added", name=name))


@router.callback_query(F.data.startswith("check|"))
async def control(callback: CallbackQuery, bot: Bot, config: Config, db: Database, design: Design) -> None:
    data = (callback.data or "").split("|")
    message = callback.message
    if len(data) != 3 or not data[1].isdigit() or not isinstance(message, Message):
        await callback.answer()
        return
    _, sub_id, action = data
    matches = await read_subscriptions(db, "id=? AND owner=? AND chat=? AND thread=?",
                                       int(sub_id), callback.from_user.id, message.chat.id,
                                       message.message_thread_id or 0)
    if not matches or not await authorized(callback.from_user.id, message.chat.id, config, db, bot):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return
    sub = matches[0]
    if action == "now":
        key, now = (sub.owner, sub.service, sub.account), time.monotonic()
        if sub.paused or manual_scans.get(key, 0) > now:
            await callback.answer("چکر متوقف است یا به‌تازگی بررسی شده است.", show_alert=True)
            return
        if len(manual_scans) >= 1024:
            for item, expiration in list(manual_scans.items()):
                if expiration <= now:
                    del manual_scans[item]
        manual_scans[key] = now + 60
        await db.db.execute("UPDATE subscriptions SET next_check=0, revision=revision+1 WHERE id=?", (sub.id,))
        await db.db.commit()
        await callback.answer("بررسی به صف اضافه شد.")
        return
    if action == "delete":
        await db.db.execute("DELETE FROM subscriptions WHERE id=?", (sub.id,))
    elif action == "pause":
        await db.db.execute("UPDATE subscriptions SET paused=?, seen='', next_check=0, revision=revision+1 WHERE id=?",
                            (not sub.paused, sub.id))
    elif action == "info":
        await callback.answer()
        await message.reply(
            design.text("check_details", name=sub.account, kind=KINDS.get(sub.kind, KINDS["posts"])),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [button("🔎 بررسی الآن", f"check|{sub.id}|now")],
            ]),
        )
        return
    else:
        await callback.answer()
        return
    await db.db.commit()
    current = message.reply_markup
    if current:
        rows = []
        for row in current.inline_keyboard:
            if any(btn.callback_data == f"check|{sub.id}|info" for btn in row):
                if action == "pause":
                    row[1].text = "⏸️" if sub.paused else "▶️"
                else:
                    continue
            rows.append(row)
        with suppress(TelegramAPIError):
            await message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
    await callback.answer()


async def run_checkers(bot: Bot, config: Config, db: Database, design: Design, downloader: Downloader,
                       force_join: ForceJoinMiddleware, username: str) -> None:
    enabled = False
    while True:
        active = await db.get_setting("feature:checkers") == "on"
        if not active:
            if enabled:
                await db.db.execute("UPDATE subscriptions SET seen='', next_check=0, revision=revision+1")
                await db.db.commit()
            enabled = False
            await asyncio.sleep(10)
            continue
        enabled = True
        now = int(time.time())
        saved_interval = await db.get_setting("checker:interval")
        interval = int(saved_interval) * 60 if saved_interval and saved_interval.isdecimal() else INTERVAL
        recent_cache: dict[tuple[str, str, str], list[str]] = {}
        subs = await read_subscriptions(db, "paused=0 AND next_check<=? ORDER BY next_check LIMIT 8", now)
        for sub in subs:
            reserved = await db.db.execute(
                "UPDATE subscriptions SET next_check=? WHERE id=? AND revision=? AND paused=0",
                (now + interval, sub.id, sub.revision),
            )
            await db.db.commit()
            if not reserved.rowcount:
                continue
            try:
                if not await authorized(sub.owner, sub.chat, config, db, bot):
                    continue
                group = sub.chat if sub.chat < 0 else None
                if not await force_join.is_member(bot, sub.owner, group=group):
                    continue
                key = (sub.service, sub.account, sub.kind)
                if key not in recent_cache:
                    # Scans share the bounded preparation capacity with ordinary requests.
                    async with downloader.inspections:
                        recent_cache[key] = await (
                            recent_instagram(downloader, sub.account, "posts" if sub.kind == "videos" else sub.kind) if sub.service == "instagram"
                            else recent_youtube(downloader, sub.account, sub.kind)
                        )
                recent = recent_cache[key]
                previous = json.loads(sub.seen) if sub.seen else []
                if await db.get_setting("feature:checkers") != "on":
                    continue
                seen = list(dict.fromkeys(recent + previous))[:250]
                updated = await db.db.execute(
                    "UPDATE subscriptions SET seen=? WHERE id=? AND paused=0 AND revision=?",
                    (json.dumps(seen), sub.id, sub.revision),
                )
                await db.db.commit()
                if updated.rowcount and sub.seen:
                    fresh = [link for link in recent if link not in previous][:5]
                    for link in reversed(fresh):
                        if not await read_subscriptions(db, "id=? AND paused=0 AND revision=?", sub.id, sub.revision):
                            break
                        try:
                            await deliver_check(sub, link, bot, config, db, design, downloader, username)
                        except (TelegramAPIError, DownloadError):
                            log.info("Checker delivery failed for %s", sub.service)
            except (TelegramAPIError, DownloadError, TimeoutError):
                log.info("Checker scan failed for %s", sub.service)
            except Exception:
                log.exception("Checker worker failed for %s", sub.service)
        await asyncio.sleep(10)


async def deliver_check(sub: Subscription, url: str, bot: Bot, config: Config, db: Database,
                        design: Design, downloader: Downloader, username: str) -> None:
    if await db.get_setting("feature:checkers") != "on" or not await authorized(
        sub.owner, sub.chat, config, db, bot
    ):
        return
    message = await bot.send_message(sub.chat, design.text("check_new", name=sub.account, url=url),
                                     message_thread_id=sub.thread or None)
    status = StatusMessage(bot, design, sub.chat, message.message_id,
                           thread_id=sub.thread or None, service=sub.service)
    try:
        if sub.service == "youtube":
            if post_id := youtube_post_id(url):
                await send_youtube_post(status, downloader, db, sub.owner, None, post_id, username,
                                        checker=True)
                return
            if "/shorts/" not in url:
                await show_youtube_menu(message, bot, status, url, config, design, downloader,
                                        owner=sub.owner, cookies_service="youtube_checker", db=db)
                return
            job = Job(Platform.YOUTUBE, url, cache_key(Platform.YOUTUBE, url, "v720"), height=720,
                      cookies_service="youtube_checker")
        else:
            job = Job(Platform.INSTAGRAM, url, cache_key(Platform.INSTAGRAM, url),
                      cookies_service="instagram_checker")
        await run_job(job, status, bot, sub.chat, None, sub.owner, config, db, design, downloader, username)
        if not status.keep:
            await status.delete()
    except DownloadError:
        await status.show("err_download")
        raise
    finally:
        await status.stop()
