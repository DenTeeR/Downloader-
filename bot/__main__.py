"""Entry point: python -m bot"""
from __future__ import annotations

import asyncio
import fcntl
import logging
import time

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import PRODUCTION, TelegramAPIServer
from aiogram.enums import ParseMode

from .commands import set_commands
from .config import Config, load_config
from .database import Database
from .handlers import setup_routers
from .handlers.adult import timed_deletes
from .handlers.backups import scheduled_backups
from .handlers.checkers import run_checkers
from .handlers.cookie_health import cookie_health_worker
from .handlers.updates import update_status
from .middlewares import ForceJoinMiddleware, UserMiddleware
from .services.downloader import Downloader
from .services.radio import Radio
from .ui import Design
from .ui.fallback import PremiumEmojiFallback

log = logging.getLogger("bot")


async def prune_galleries(db: Database, downloader: Downloader) -> None:
    while True:
        now = time.time()
        await db.prune_shares(now)
        for token in await db.prune_galleries(now):
            downloader.cleanup(downloader.gallery_root / token)
        for folder in downloader.gallery_root.iterdir():
            if folder.is_dir() and folder.stat().st_mtime < now - 86400:
                if not await db.gallery_get(folder.name):
                    downloader.cleanup(folder)
        await asyncio.sleep(600)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config()
    config.database_path.parent.mkdir(parents=True, exist_ok=True)
    with config.database_path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        await serve(config)


async def serve(config: Config) -> None:
    db = Database(config.database_path)
    await db.connect()
    design = Design(db)
    await design.load()

    downloader = Downloader(config)
    radio = Radio(config.radio_targets, downloader)
    downloader.cleanup_all()  # leftovers from a previous run

    api = (TelegramAPIServer.from_base(config.bot_api_server, is_local=True)
           if config.bot_api_server else PRODUCTION)
    # Long timeout: uploading big videos can take minutes.
    session = AiohttpSession(api=api, proxy=config.proxy, timeout=900)
    session.middleware(PremiumEmojiFallback())
    bot = Bot(
        token=config.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    try:
        me = await bot.get_me()
    except BaseException:
        await db.close()
        await bot.session.close()
        raise

    force_join = ForceJoinMiddleware(config, db)
    dp = Dispatcher(
        config=config, db=db, design=design, downloader=downloader,
        force_join=force_join, bot_username=me.username, radio=radio,
    )
    user_mw = UserMiddleware(db)
    for observer in (dp.message, dp.callback_query):
        observer.outer_middleware(user_mw)
        observer.outer_middleware(force_join)
    dp.include_router(setup_routers())

    try:
        await set_commands(bot, design)
    except BaseException:
        await db.close()
        await bot.session.close()
        raise

    log.info("Bot @%s started (max file size %d MB, API: %s)", me.username,
             config.max_file_size // (1024 * 1024), config.bot_api_server or "cloud")
    tasks = [
        asyncio.create_task(prune_galleries(db, downloader)),
        asyncio.create_task(timed_deletes(bot, db)),
        asyncio.create_task(scheduled_backups(bot, config, db)),
        asyncio.create_task(update_status(bot, config)),
        asyncio.create_task(cookie_health_worker(bot, config, db, downloader)),
        asyncio.create_task(run_checkers(bot, config, db, design, downloader, force_join, me.username)),
    ]
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await radio.close()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code not in (None, 0):
            raise
