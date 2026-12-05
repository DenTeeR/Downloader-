"""The main flow: user sends a link -> bot downloads -> bot sends the files.
Every message shown here is a designable screen (see bot/ui/texts.py)."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from dataclasses import asdict, dataclass, field

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.enums import ChatAction, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto,
    Message, ReactionTypeEmoji, ReplyParameters,
)
from aiogram.utils.chat_action import ChatActionSender

from ..alerts import maybe_alert_cookies
from ..config import Config
from ..database import Database
from ..middlewares import ForceJoinMiddleware
from ..platforms import (
    ADULT_PLATFORMS, Platform, cache_key, detect_platform, expand_short_link, extract_url,
    is_youtube_playlist_only, youtube_id,
)
from ..progress import StatusMessage
from ..sender import from_cache, from_files, send_items
from ..services.adult import adult_allowed, adult_video
from ..services.adult_catalog import query_from_link, search_videos
from ..services.adult_cover import COVER_DOMAINS, fetch_cover, trusted_image
from ..services.downloader import Downloader, Job, Plan
from ..services.media import DownloadError
from ..services.music import MusicCatalog, is_music_collection
from ..services.queue import DownloadQueue
from ..services.ytdlp import YtDlp
from ..services.youtube_posts import fetch_post, youtube_post_id
from ..ui import Btn, Design, Raw
from ..ui.keyboards import QUALITY_NAMES
from ..ui.texts import GALLERY_PLATFORMS
from .gallery import deliver_gallery, gallery_buttons, gallery_caption, gallery_mode
from .shares import offer_share
from .radio import playback_button
from ..ui.menus import media_keyboard
from ..ui.screens import send_screen
from ..utils import TTLStore, fa, format_duration, format_size, truncate

log = logging.getLogger(__name__)
router = Router(name="download")

# Users with a download in progress (one job per user at a time).
active_users: set[int] = set()


@dataclass
class YoutubeRequest:
    user_id: int
    chat_id: int
    reply_to: int | None
    url: str
    video_id: str
    title: str
    channel: str
    duration: str
    qualities: dict[int, int | None] = field(default_factory=dict)
    audio_size: int | None = None
    thread_id: int | None = None
    menu_id: int | None = None
    cookies_service: str | None = None
    platform: Platform = Platform.YOUTUBE
    thumbnail: str | None = None
    audio_available: bool = True


youtube_requests: TTLStore[YoutubeRequest] = TTLStore(ttl=3600)
adult_searches = TTLStore(ttl=86400)


def build_caption(design: Design, title: str | None, bot_username: str,
                  service: str | None = None) -> str:
    if title and title.strip():
        return design.text(StatusMessage.scoped_key(service, "media_caption"), title=truncate(title.strip(), 300), bot=bot_username)
    return design.text(StatusMessage.scoped_key(service, "media_caption_notitle"), bot=bot_username)


async def report_error(bot: Bot, config: Config, status: StatusMessage | None,
                       exc: DownloadError, suffix: str = "", markup=None, *, db: Database | None = None) -> None:
    await maybe_alert_cookies(bot, config, exc.key, db)
    if status:
        if db and status.service and exc.key != "music_stopped":
            await db.record_error(status.service, exc.key)
        await status.show(exc.key, markup, suffix=suffix, **exc.params)


# --------------------------------------------------------------------------- #
#  Incoming links                                                              #
# --------------------------------------------------------------------------- #

async def react(message: Message, db: Database, *, music: bool = False, invalid: str = "") -> None:
    if await db.get_setting("feature:reactions") == "off":
        return
    if invalid:
        emoji = await db.get_setting("reaction:" + invalid) or "off"
    else:
        emoji = await db.get_setting("reaction:music" if music else "reaction:media")
    if emoji != "off":
        with suppress(TelegramAPIError, TimeoutError):
            async with asyncio.timeout(2):
                await message.react([ReactionTypeEmoji(emoji=emoji or ("🔥" if music else "👾"))])


@router.message(Command("download"))
@router.message((F.text & ~F.text.startswith("/")) | F.caption)
async def on_message(message: Message, bot: Bot, config: Config, db: Database,
                     design: Design, downloader: Downloader, bot_username: str,
                     url_override: str | None = None,
                     download_queue: DownloadQueue | None = None) -> None:
    private = message.chat.type == ChatType.PRIVATE
    if not private and (
        await db.get_setting("feature:groups") == "off" or
        (message.from_user and message.from_user.is_bot)
    ):
        return
    explicit = bool(message.text and message.text.split(maxsplit=1)[0].startswith("/download"))
    url = url_override or extract_url(message.text or message.caption)
    if not url:
        if private or explicit:
            await react(message, db, invalid="missing")
            await send_screen(bot, message.chat.id, design, "send_link", thread_id=message.message_thread_id)
        return
    platform = detect_platform(url)
    if platform is None:
        if private or explicit:
            await react(message, db, invalid="invalid")
            await send_screen(bot, message.chat.id, design, "unsupported",
                              reply_to=message.message_id, thread_id=message.message_thread_id)
        return

    user_id = message.from_user.id if message.from_user else message.chat.id
    if platform in ADULT_PLATFORMS:
        if not await adult_allowed(db, config, platform.value, user_id, message.chat.id):
            if private:
                await message.reply(design.text("unsupported"))
            return
        query = query_from_link(platform, url)
        if not query and not (url := adult_video(platform, url)):
            await message.reply(design.text("err_unsupported_link"))
            return
        if await db.has_pending_download(user_id) or user_id in active_users:
            await message.reply(design.text("busy"))
            return
        active_users.add(user_id)
        status = None
        try:
            delete_source = await db.get_setting("adult:delete_source") != "off"
            if delete_source:
                try:
                    await message.delete()
                except TelegramAPIError:
                    await message.reply(design.text("adult_delete_failed"))
                    return
            status = await StatusMessage.create(bot, design, message.chat.id,
                                                None if delete_source else message.message_id,
                                                "checking", thread_id=message.message_thread_id,
                                                service=platform.value)
            if query:
                async with downloader.inspections:
                    results = await search_videos(platform, query, config.proxy_for(platform.value))
                if not results:
                    await status.show("err_no_media")
                    return
                token = adult_searches.put((user_id, message.chat.id, message.message_thread_id,
                                            status.message_id, platform, results))
                await show_adult_search(status, token, results, 0)
                return
            await show_youtube_menu(message, bot, status, url, config, design, downloader,
                                    platform=platform, detached=delete_source,
                                    spoiler=await db.get_setting(f"adult:{platform.value}:cover") != "off")
        except DownloadError as exc:
            await report_error(bot, config, status, exc, db=db)
        except TelegramAPIError:
            if status:
                await status.show("error_generic")
        finally:
            active_users.discard(user_id)
        return

    if await db.has_pending_download(user_id) or user_id in active_users:
        await send_screen(bot, message.chat.id, design, "busy", reply_to=message.message_id,
                          thread_id=message.message_thread_id)
        return

    if download_queue:
        active_users.add(user_id)
        try:
            status = await StatusMessage.create(bot, design, message.chat.id, message.message_id,
                                                "queued", thread_id=message.message_thread_id,
                                                service=platform.value)
            source = message.model_dump(mode="json", by_alias=True, include={
                "message_id", "date", "chat", "from_user", "message_thread_id", "is_topic_message",
            }, exclude_none=True)
            lane = "inspect" if platform is Platform.YOUTUBE and not youtube_post_id(url) else "media"
            state = await download_queue.enqueue(lane, user_id, message.chat.id, status.message_id,
                                                 {"source": source, "url": url, "platform": platform.value,
                                                  "sticker": status._sticker_msg})
            if state != "queued":
                await status.show(state)
            return
        finally:
            active_users.discard(user_id)
    active_users.add(user_id)
    try:
        status = await StatusMessage.create(bot, design, message.chat.id, message.message_id,
                                            "checking", thread_id=message.message_thread_id,
                                            service=platform.value)
        await process_link(message, url, platform, status, config, db, downloader, bot_username)
    finally:
        active_users.discard(user_id)


async def process_link(message: Message, url: str, platform: Platform, status: StatusMessage,
                       config: Config, db: Database, downloader: Downloader, bot_username: str) -> None:
    bot, design = status.bot, status.design
    user_id = message.from_user.id if message.from_user else message.chat.id
    try:
        url = await expand_short_link(url, config.proxy_for(platform.value))
        if detect_platform(url) != platform:
            raise DownloadError("err_unsupported_link")
        await react(message, db, music=platform in {Platform.SPOTIFY, Platform.SOUNDCLOUD, Platform.DEEZER})
        if platform is Platform.YOUTUBE:
            if post_id := youtube_post_id(url):
                if await db.get_setting("feature:youtube_posts") != "on":
                    await status.show("youtube_posts_disabled")
                    return
                await send_youtube_post(status, downloader, db, user_id, message.message_id,
                                        post_id, bot_username)
                return
            await show_youtube_menu(message, bot, status, url, config, design, downloader, db=db)
            return
        if is_music_collection(platform, url):
            # Music handlers also reuse the normal download path for selected tracks.
            from .music import open_catalog
            async with downloader.semaphore:
                catalog = await MusicCatalog(downloader).collection(url)
            await open_catalog(status, catalog, user_id, radio=bool(
                downloader.radio and status.chat_id in downloader.radio.stations
            ))
            return
        plan = await downloader.plan(platform, url)
        await run_plan(plan, status, bot, message.chat.id, message.message_id, user_id,
                       config, db, design, downloader, bot_username)
    except DownloadError as exc:
        log.info("Download failed for %s: %s", platform.value, exc.key)
        await report_error(bot, config, status, exc, db=db)
    except Exception:
        log.exception("Unexpected error for %s", platform.value)
        if status:
            await status.show("error_generic")
    finally:
        await status.stop()


@router.message(Command("insta"))
async def instagram_stories(message: Message, command: CommandObject, bot: Bot, config: Config,
                            db: Database, design: Design, downloader: Downloader,
                            bot_username: str, download_queue: DownloadQueue | None = None) -> None:
    from ..services.checkers import IG_USER
    username = (command.args or "").strip().removeprefix("@")
    if not IG_USER.fullmatch(username):
        await message.reply(design.text("insta_usage"))
        return
    await on_message(message, bot, config, db, design, downloader, bot_username,
                     url_override=f"https://www.instagram.com/stories/{username}/", download_queue=download_queue)


async def show_adult_search(status: StatusMessage, token: str,
                            results: list[tuple[str, str]], page: int) -> None:
    start = page * 8
    rows = [[InlineKeyboardButton(text=truncate(title or f"ویدیو {index + 1}", 58),
                                  callback_data=f"as|{token}|v{index}")]
            for index, (_, title) in enumerate(results[start:start + 8], start)]
    navigation = [
        InlineKeyboardButton(text=label, callback_data=f"as|{token}|p{destination}")
        for label, destination in (("⏮ قبلی", page - 1), ("⏭ بعدی", page + 1))
        if 0 <= destination * 8 < len(results)
    ]
    if navigation:
        rows.append(navigation)
    await status.show("adult_search_results", InlineKeyboardMarkup(inline_keyboard=rows),
                      page=fa(page + 1), total=fa((len(results) + 7) // 8))


@router.callback_query(F.data.startswith("as|"))
async def choose_adult_result(callback: CallbackQuery, bot: Bot, config: Config, db: Database,
                              design: Design, downloader: Downloader) -> None:
    parts = (callback.data or "").split("|")
    message = callback.message
    record = adult_searches.get(parts[1]) if len(parts) == 3 else None
    if not record or not isinstance(message, Message):
        await callback.answer(design.text("yt_expired"), show_alert=True)
        return
    owner, chat, thread, source, platform, results = record
    if (callback.from_user.id, message.chat.id, message.message_thread_id, message.message_id) != (
        owner, chat, thread, source
    ) or not await adult_allowed(db, config, platform.value, owner, chat) or (
        chat < 0 and await db.get_setting("feature:groups") == "off"
    ):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return
    status = StatusMessage(bot, design, chat, source, thread_id=thread, service=platform.value)
    choice = parts[2]
    if len(choice) > 3 or not choice[1:].isascii() or not choice[1:].isdigit():
        await callback.answer()
        return
    index = int(choice[1:])
    if choice[0] == "p" and index * 8 < len(results):
        await callback.answer()
        await show_adult_search(status, parts[1], results, index)
    elif choice[0] == "v" and index < len(results):
        if await db.has_pending_download(owner) or owner in active_users:
            await callback.answer(design.text("busy_alert"), show_alert=True)
            return
        active_users.add(owner)
        try:
            await callback.answer()
            await show_youtube_menu(
                message, bot, status, results[index][0], config, design, downloader, owner=owner, platform=platform,
                detached=True, spoiler=await db.get_setting(f"adult:{platform.value}:cover") != "off",
            )
            adult_searches.pop(parts[1])
        except DownloadError as exc:
            await report_error(bot, config, status, exc, db=db)
            await show_adult_search(status, parts[1], results, index // 8)
        finally:
            active_users.discard(owner)
    else:
        await callback.answer()


async def run_plan(plan: Plan, status: StatusMessage, bot: Bot, chat_id: int, reply_to: int | None,
                   user_id: int, config: Config, db: Database, design: Design,
                   downloader: Downloader, bot_username: str, *,
                   stop: asyncio.Event | None = None) -> int:
    if stop and stop.is_set():
        return 0
    if len(plan.jobs) == 1:
        try:
            await run_job(plan.jobs[0], status, bot, chat_id, reply_to, user_id,
                          config, db, design, downloader, bot_username, stop=stop)
        except DownloadError as exc:
            if exc.key == "music_stopped":
                return 0
            raise
        if not status.keep:
            await status.delete()
        return 1

    banner = design.text("playlist_header", title=plan.title or "Playlist",
                         count=fa(len(plan.jobs)))
    if plan.truncated_from:
        banner += design.text("playlist_truncated", total=fa(plan.truncated_from),
                              count=fa(len(plan.jobs)))
    status.banner = banner
    ok = 0
    for index, job in enumerate(plan.jobs):
        if index:
            await asyncio.sleep(2 if status.chat_id < 0 else 1)
        if stop and stop.is_set():
            return index
        try:
            await run_job(job, status, bot, chat_id, None, user_id,
                          config, db, design, downloader, bot_username, stop=stop)
            ok += 1
        except DownloadError as exc:
            if exc.key == "music_stopped":
                return index
            log.info("Playlist item failed for %s: %s", job.platform.value, exc.key)
            await maybe_alert_cookies(bot, config, exc.key, db)
            item = job.spotify.search_query if job.spotify else job.url
            await bot.send_message(chat_id, design.text(
                "playlist_item_failed", error=Raw(design.text(exc.key, **exc.params)), item=item),
                message_thread_id=status.thread_id)
        except Exception:
            log.exception("Playlist item crashed %s", job.url)
    status.prefix = ""
    status.controls = None
    await status.show("playlist_done", ok=fa(ok), total=fa(len(plan.jobs)))
    return len(plan.jobs)


async def run_job(job: Job, status: StatusMessage, bot: Bot, chat_id: int,
                  reply_to: int | None, user_id: int, config: Config, db: Database,
                  design: Design, downloader: Downloader, bot_username: str,
                  title_hint: str | None = None, *, stop: asyncio.Event | None = None) -> None:
    """Download one job and send it; raises DownloadError on failure."""
    status.prefix = design.text("item_label", index=fa(job.index), total=fa(job.total)) \
        if job.total else ""
    service = job.platform.value
    is_gallery = job.platform in GALLERY_PLATFORMS
    adult = job.platform in ADULT_PLATFORMS
    mode = await gallery_mode(db, job.platform) if is_gallery else "album"
    if job.platform is Platform.INSTAGRAM and "/stories/" in job.url:
        mode = "slides"
    keyboard = await gallery_buttons(db, design, service, job.url) if is_gallery else media_keyboard(design)

    async def share_audio(message: Message) -> None:
        play = await playback_button(message, job, db, design, downloader.radio)
        await offer_share(message, bot, db, design, keyboard, extra=play)

    def music_caption(item: dict, fallback: str) -> str:
        if share and item.get("title"):
            return design.text("music_audio_caption", title=truncate(item["title"], 160),
                               artist=truncate(item.get("performer") or "", 160),
                               duration=format_duration(item.get("duration")))
        return fallback

    deletion = 0
    if adult:
        if not await adult_allowed(db, config, service, user_id, chat_id):
            raise DownloadError("err_unsupported_link")
        scope = "private" if chat_id > 0 else "groups"
        if await db.get_setting(f"adult:delete:{scope}") != "off":
            deletion = int(await db.get_setting("adult:delay") or 10)
        keyboard = None
    share = share_audio if job.platform in {Platform.SPOTIFY, Platform.SOUNDCLOUD} else None
    key = job.key + ":original" if share and config.music_keep_format else job.key
    if chat_id < 0 and await db.get_setting("feature:groups") == "off":
        raise DownloadError("err_groups_disabled")

    # 1) Already sent before? Re-send by file_id, no download needed.
    if not adult and config.cache_enabled and mode == "album" and (cached := await db.cache_get(key)):
        try:
            await status.show("from_cache")
            if stop and stop.is_set():
                raise DownloadError("music_stopped")
            await send_items(bot, chat_id, from_cache(cached["items"]),
                             design.text(f"{service}_description", title=truncate(cached.get("title") or "", 160),
                                         description=truncate(cached["description"], 680), bot=bot_username)
                             if is_gallery and cached.get("description") else
                             music_caption(cached["items"][0],
                                           build_caption(design, cached.get("title"), bot_username, service)),
                             reply_to, keyboard, thread_id=status.thread_id, on_sent=share)
            await db.log_download(user_id, job.platform.value, job.url, True)
            return
        except TelegramBadRequest:
            await db.cache_delete(key)  # stale file_id (e.g. bot token changed)

    # 2) Download.
    workdir = downloader.new_workdir()
    started = time.monotonic()
    try:
        if downloader.semaphore.locked():
            await status.show("queued")
        async with downloader.semaphore:
            await status.start_progress("downloading")
            files = await downloader.run(job, workdir, progress=status.report)
            await status.stop()

        if stop and stop.is_set():
            raise DownloadError("music_stopped")
        sendable = [f for f in files if f.size <= config.max_file_size]
        if not sendable:
            raise DownloadError("too_large", size=format_size(max(f.size for f in files)),
                                limit=format_size(config.max_file_size))

        # 3) Upload.
        if adult and not await adult_allowed(db, config, service, user_id, chat_id):
            raise DownloadError("err_unsupported_link")
        if chat_id < 0 and await db.get_setting("feature:groups") == "off":
            raise DownloadError("err_groups_disabled")
        prepared = time.monotonic()
        await status.show("uploading")
        if job.spotify:
            title = job.spotify.search_query
        else:
            title = title_hint or (sendable[0].title if len(sendable) == 1 else None)
        caption = music_caption(
            {"title": sendable[0].title, "performer": sendable[0].performer,
             "duration": sendable[0].duration}, build_caption(design, title, bot_username, service),
        )
        if is_gallery:
            if len(sendable) == len(files) and await deliver_gallery(
                db, downloader, job, sendable, mode, status, user_id, reply_to, title, caption, bot_username
            ):
                await db.record_speed(service, sum(f.size for f in sendable),
                                      prepared - started, time.monotonic() - prepared)
                await db.log_download(user_id, service, job.url, True)
                return
            caption = gallery_caption(design, job, sendable[0], bot_username, caption)
        outgoing = from_files(sendable, shared_root=(
            config.download_dir if config.local_api_shared_files else None
        ), video_cover=adult)
        if adult:
            if deletion:
                notice = design.text("adult_delete_notice", time=fa(deletion))
                caption = notice + "\n\n" + caption
            spoiler = await db.get_setting(f"adult:{service}:video") != "off"
            for item in outgoing:
                item.spoiler = spoiler

        if adult and await db.get_setting("adult:handoff") == "on":
            if not downloader.handoff:
                raise DownloadError("adult_handoff_unavailable")
            await downloader.handoff.offer(sendable[0], status, user_id, service, caption, spoiler, deletion)
            await db.log_download(user_id, service, job.url, True)
            return

        async def delete_later(message: Message) -> None:
            await db.schedule_delete(message.chat.id, message.message_id, time.time() + deletion)

        action = {"video": ChatAction.UPLOAD_VIDEO, "audio": ChatAction.UPLOAD_VOICE,
                  "photo": ChatAction.UPLOAD_PHOTO}.get(sendable[0].kind,
                                                        ChatAction.UPLOAD_DOCUMENT)
        async with ChatActionSender(bot=bot, chat_id=chat_id, action=action,
                                    message_thread_id=status.thread_id):
            items = await send_items(bot, chat_id, outgoing,
                                     caption, reply_to, keyboard, thread_id=status.thread_id,
                                     on_sent=delete_later if deletion else share)

        await db.record_speed(service, sum(f.size for f in sendable),
                              prepared - started, time.monotonic() - prepared)
        skipped = len(files) - len(sendable)
        if skipped:
            await send_screen(bot, chat_id, design, "some_skipped", count=fa(skipped),
                              limit=format_size(config.max_file_size), thread_id=status.thread_id)
        elif not adult and config.cache_enabled and items and mode == "album":
            await db.cache_set(key, {"title": title, "items": items,
                                         "description": sendable[0].description if is_gallery else None})
        await db.log_download(user_id, job.platform.value, job.url, True)
    except DownloadError as exc:
        if exc.key != "music_stopped":
            await db.log_download(user_id, job.platform.value, job.url, False)
        raise
    finally:
        await status.stop()
        downloader.cleanup(workdir)


# --------------------------------------------------------------------------- #
#  YouTube: quality menu                                                       #
# --------------------------------------------------------------------------- #

async def send_youtube_post(status: StatusMessage, downloader: Downloader, db: Database,
                            user_id: int, reply_to: int | None, post_id: str, bot_username: str,
                            *, checker: bool = False) -> None:
    url = f"https://www.youtube.com/post/{post_id}"
    job = Job(Platform.YOUTUBE, url, f"ytpost:{post_id}",
              cookies_service="youtube_checker" if checker else None)
    work = downloader.new_workdir()
    try:
        async with downloader.semaphore:
            await status.show("downloading")
            post = await fetch_post(post_id, downloader.config, downloader.cookies, work,
                                    "youtube_checker" if checker else "youtube")
        if not checker and await db.get_setting("feature:youtube_posts") != "on":
            await status.show("youtube_posts_disabled")
            return
        if not post.files:
            if not post.text:
                raise DownloadError("err_no_media")
            await status.show("youtube_post_text", text=truncate(post.text, 3000))
        elif not await deliver_gallery(db, downloader, job, post.files, "slides", status,
                                       user_id, reply_to, "YouTube", "", bot_username):
            markup = await gallery_buttons(db, status.design, "youtube", url)
            caption = gallery_caption(status.design, job, post.files[0], bot_username, "")
            await send_items(status.bot, status.chat_id, from_files(post.files), caption, reply_to,
                             markup, thread_id=status.thread_id)
            await status.delete()
        else:
            await status.delete()
        await db.log_download(user_id, "youtube", url, True)
    except DownloadError:
        await db.log_download(user_id, "youtube", url, False)
        raise
    finally:
        downloader.cleanup(work)


def _thumb(video_id: str, size: str = "hqdefault") -> str:
    return f"https://i.ytimg.com/vi/{video_id}/{size}.jpg"


def youtube_keyboard(design: Design, token: str, request: YoutubeRequest, limit: int):
    buttons: dict[str, Btn] = {}
    for height, size in request.qualities.items():
        if height in QUALITY_NAMES:
            buttons[f"q{height}"] = Btn(callback=f"yt|{token}|v{height}", params={
                "quality": QUALITY_NAMES[height], "size": format_size(size),
                "warn": " ⛔️" if size and size > limit else "",
            })
    if request.audio_available:
        buttons["audio"] = Btn(callback=f"yt|{token}|a",
                               params={"size": format_size(request.audio_size)})
    buttons["thumb"] = Btn(callback=f"yt|{token}|t")
    buttons["cancel"] = Btn(callback=f"yt|{token}|x")
    if request.platform in ADULT_PLATFORMS:
        buttons.pop("thumb", None)
        keyboard = design.keyboard(request.platform.value, buttons)
        if keyboard and request.platform is Platform.TIKPORN:
            extras = [InlineKeyboardButton(text=f"{height}p · {format_size(size)}",
                                           callback_data=f"yt|{token}|v{height}")
                      for height, size in request.qualities.items() if height not in QUALITY_NAMES]
            keyboard.inline_keyboard[0:0] = [extras[i:i+2] for i in range(0, len(extras), 2)]
        return keyboard
    return design.keyboard("youtube", buttons)


async def show_youtube_menu(message: Message, bot: Bot, status: StatusMessage, url: str,
                            config: Config, design: Design, downloader: Downloader, *,
                            owner: int | None = None, cookies_service: str | None = None,
                            platform: Platform = Platform.YOUTUBE, detached: bool = False,
                            spoiler: bool = False, db: Database | None = None) -> None:
    if platform is Platform.YOUTUBE and (is_youtube_playlist_only(url) or not youtube_id(url)):
        raise DownloadError("yt_playlist")
    async with downloader.inspections:
        info = await downloader.ytdlp.extract(url, cookies_service or platform.value)
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise DownloadError("yt_live")

    adult = platform in ADULT_PLATFORMS
    sizes = YtDlp.youtube_qualities(info, include_hls=adult, native=platform is Platform.TIKPORN)
    if adult:
        sizes = [(height, estimate) for height, estimate in sizes
                 if estimate is None or estimate <= config.max_file_size]
    request = YoutubeRequest(
        user_id=owner or (message.from_user.id if message.from_user else message.chat.id),
        chat_id=message.chat.id,
        reply_to=None if detached else message.message_id,
        url=url if platform in ADULT_PLATFORMS else info.get("webpage_url") or url,
        video_id=info["id"],
        title=info.get("title") or "YouTube",
        channel=info.get("channel") or info.get("uploader") or "—",
        duration=format_duration(info.get("duration")),
        qualities=dict(sizes),
        audio_size=YtDlp.audio_size(info),
        audio_available=not adult or any(item.get("acodec") != "none" for item in info.get("formats") or []),
        thread_id=message.message_thread_id,
        cookies_service=cookies_service, platform=platform,
        thumbnail=info.get("thumbnail") if platform in ADULT_PLATFORMS else _thumb(info["id"]),
    )
    token = youtube_requests.put(request)
    caption = design.text(StatusMessage.scoped_key(platform.value, "yt_menu"), title=truncate(request.title, 200),
                          channel=request.channel, duration=request.duration)
    markup = youtube_keyboard(design, token, request, config.max_file_size)
    page = status.service or platform.value
    with TemporaryDirectory() as directory:
        cover = await fetch_cover(page, url, info, Path(directory), config.proxy_for(page)) if adult else None
        photo = FSInputFile(cover) if cover else request.thumbnail
        if isinstance(photo, str) and page in COVER_DOMAINS and not trusted_image(photo, COVER_DOMAINS[page]):
            photo = None
        if photo:
            with suppress(TelegramAPIError):
                await bot.edit_message_media(
                    chat_id=status.chat_id, message_id=status.message_id, reply_markup=markup,
                    media=InputMediaPhoto(media=photo, caption=caption, parse_mode="HTML",
                                          has_spoiler=spoiler or None),
                )
                status.is_caption = True
        if not status.is_caption:
            await status.set(caption, markup)
    await status._swap_sticker(StatusMessage.scoped_key(platform.value, "yt_menu"))
    request.menu_id = status.message_id
    if db and not adult:
        await db.save_quality_menu(token, asdict(request))


@router.callback_query(F.data.startswith("yt|"))
async def on_youtube_choice(callback: CallbackQuery, bot: Bot, config: Config, db: Database,
                            design: Design, downloader: Downloader, bot_username: str,
                            download_queue: DownloadQueue | None = None) -> None:
    parts = (callback.data or "").split("|", 2)
    if len(parts) != 3:
        await callback.answer()
        return
    _, token, option = parts
    request = youtube_requests.get(token)
    if request is None and (saved := await db.load_quality_menu(token)):
        request = youtube_request(saved)
    msg = callback.message
    if request is None or not isinstance(msg, Message):
        await callback.answer(design.text("yt_expired"), show_alert=True)
        return
    if (
        request.user_id != callback.from_user.id or request.chat_id != msg.chat.id or
        request.menu_id != msg.message_id or
        (msg.message_thread_id is not None and msg.message_thread_id != request.thread_id)
    ):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return

    if msg.chat.type != ChatType.PRIVATE and await db.get_setting("feature:groups") == "off":
        await callback.answer()
        return

    if request.cookies_service == "youtube_checker" and await db.get_setting("feature:checkers") != "on":
        await callback.answer()
        return

    if request.platform in ADULT_PLATFORMS and not await adult_allowed(
        db, config, request.platform.value, request.user_id, request.chat_id
    ):
        await callback.answer(design.text("yt_not_yours"), show_alert=True)
        return

    if option == "x":
        youtube_requests.pop(token)
        await db.delete_quality_menu(token)
        await callback.answer(design.text("cancelled"))
        try:
            await msg.delete()
        except TelegramAPIError:
            pass
        return

    if option == "t" and request.platform is Platform.YOUTUBE:
        await callback.answer()
        caption = design.text("yt_thumb_caption", title=truncate(request.title, 200),
                              bot=bot_username)
        for size in ("maxresdefault", "hqdefault"):
            try:
                await bot.send_photo(request.chat_id, _thumb(request.video_id, size),
                                     caption=caption, reply_markup=media_keyboard(design),
                                     message_thread_id=request.thread_id)
                break
            except TelegramAPIError:
                continue
        return

    audio = option == "a"
    height = int(option[1:]) if option.startswith("v") and option[1:].isdigit() else None
    if (audio and not request.audio_available) or (not audio and height not in request.qualities):
        await callback.answer()
        return
    estimate = request.audio_size if audio else request.qualities.get(height or 0)
    if estimate and estimate > config.max_file_size * 1.05:
        await callback.answer(design.text("yt_too_big", size=format_size(estimate),
                                          limit=format_size(config.max_file_size)),
                              show_alert=True)
        return
    if await db.has_pending_download(request.user_id) or request.user_id in active_users:
        await callback.answer(design.text("busy_alert"), show_alert=True)
        return

    if download_queue and request.platform not in ADULT_PLATFORMS:
        state = await download_queue.enqueue("media", request.user_id, msg.chat.id, msg.message_id, {
            "quality": asdict(request), "token": token, "audio": audio, "height": height,
            "is_caption": bool(msg.photo),
        })
        await callback.answer(design.text(state), show_alert=state != "queued")
        return
    active_users.add(request.user_id)
    try:
        await callback.answer()
        await finish_choice(request, token, audio, height, bool(msg.photo), bot, config, db,
                            design, downloader, bot_username)
    finally:
        active_users.discard(request.user_id)


def youtube_request(payload: dict) -> YoutubeRequest:
    return YoutubeRequest(**{
        **payload, "platform": Platform(payload["platform"]),
        "qualities": {int(height): value for height, value in payload["qualities"].items()},
    })


async def finish_choice(request: YoutubeRequest, token: str, audio: bool, height: int | None,
                        is_caption: bool, bot: Bot, config: Config, db: Database, design: Design,
                        downloader: Downloader, bot_username: str) -> None:
    quality = "MP3" if audio else QUALITY_NAMES.get(height or 0, f"{height}p")
    status = StatusMessage(bot, design, request.chat_id, request.menu_id, is_caption=is_caption,
                           thread_id=request.thread_id, service=request.platform.value)
    job = Job(
        platform=request.platform, url=request.url,
        key=cache_key(request.platform, request.url, "a" if audio else f"v{height}"),
        audio=audio, height=height, cookies_service=request.cookies_service,
    )
    try:
        await status.show("yt_chosen", quality=quality, title=truncate(request.title, 150))
        await run_job(job, status, bot, request.chat_id, request.reply_to, request.user_id,
                      config, db, design, downloader, bot_username, title_hint=request.title)
        youtube_requests.pop(token)
        await db.delete_quality_menu(token)
        if not status.keep:
            await status.delete()
    except DownloadError as exc:
        log.info("Video download failed for %s: %s", request.platform.value, exc.key)
        menu = design.text(StatusMessage.scoped_key(request.platform.value, "yt_menu"), title=truncate(request.title, 200),
                           channel=request.channel, duration=request.duration)
        await report_error(bot, config, status, exc, suffix=f"\n\n{menu}",
                           markup=youtube_keyboard(design, token, request, config.max_file_size), db=db)
    except Exception:
        log.exception("Unexpected video error for %s", request.platform.value)
        await status.show("error_generic")
    finally:
        await status.stop()


async def process_ticket(owner: int, chat: int, message: int, payload: dict, *,
                         bot: Bot, config: Config, db: Database, design: Design, downloader: Downloader,
                         force_join: ForceJoinMiddleware, bot_username: str) -> None:
    status = StatusMessage(bot, design, chat, message, is_caption=payload.get("is_caption", False))
    if payload.get("sticker"):
        status._sticker_msg = payload["sticker"]
    if time.time() - payload.get("created", time.time()) > 3600:
        await status.show("yt_expired")
        return
    if (chat < 0 and await db.get_setting("feature:groups") == "off") or await db.is_banned(owner):
        await status.show("unsupported")
        return
    if not await force_join.is_member(bot, owner, group=chat if chat < 0 else None):
        await status.show("join_not_yet")
        return
    if "quality" in payload:
        request = youtube_request(payload["quality"])
        if request.cookies_service == "youtube_checker" and await db.get_setting("feature:checkers") != "on":
            await status.show("check_disabled")
            return
        if await db.load_quality_menu(payload["token"]) is None:
            await status.show("yt_expired")
            return
        await finish_choice(request, payload["token"], payload["audio"], payload["height"],
                            status.is_caption, bot, config, db, design, downloader, bot_username)
        return
    source = Message.model_validate(payload["source"], context={"bot": bot})
    platform = Platform(payload["platform"])
    status.service, status.thread_id = platform.value, source.message_thread_id
    await status.show("checking")
    await process_link(source, payload["url"], platform, status, config, db, downloader, bot_username)
