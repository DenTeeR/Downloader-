"""Regression coverage for new download paths and persistent state."""
from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import subprocess
import zipfile
from dataclasses import replace

import pytest
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import Update

from bot.config import load_config
from bot.database import Database
from bot.handlers import setup_routers
from bot.handlers.music import zip_packs
from bot.middlewares import ForceJoinMiddleware
from bot.platforms import Platform, canonical_social_post, detect_platform
from bot.services.adult import adult_allowed, adult_video
from bot.services.backups import BackupError, create_backup, restore
from bot.services.cookies import CookieError, CookiePool, cookie_documents, parse_cookies
from bot.services.downloader import Downloader, Job
from bot.services.media import DownloadError, MediaFile
from bot.services.music import Catalog, Choice, MusicCatalog
from bot.services.radio import Radio, Station
from bot.services.youtube_posts import parse_post, youtube_post_id
from bot.services.ytdlp import YtDlp
from bot.ui import Design


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456:test-secret")
    return replace(load_config(), download_dir=tmp_path / "downloads",
                   cookies_dir=tmp_path / "cookies", database_path=tmp_path / "data" / "bot.db",
                   force_join_channels=(), admin_ids=frozenset({20}), proxy=None,
                   youtube_proxy=None, gallery_proxy=None)


def test_social_post_links_are_canonical():
    x = "https://mobile.twitter.com/member/status/12345/photo/2?utm_source=foo"
    tiktok = "https://www.tiktok.com/@my.account/photo/1234?is_from_webapp=1"
    assert detect_platform(x) is Platform.TWITTER
    assert canonical_social_post(Platform.TWITTER, x) == "https://x.com/i/status/12345"
    assert canonical_social_post(Platform.TIKTOK, tiktok) == "https://www.tiktok.com/@my.account/photo/1234"
    assert canonical_social_post(Platform.TIKTOK, "https://www.tiktok.com/@my.account/live") is None
    assert canonical_social_post(Platform.TWITTER, "https://x.com.evil.test/u/status/12") is None
    assert canonical_social_post(Platform.TWITTER, "https://x.com/search?q=photos") is None


def test_cookie_zip_rotation_preserves_saved_jars(config):
    def archive():
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as file:
            file.writestr("first.txt", "sessionid=one")
            file.writestr("second.json", '[{"name":"sessionid","value":"two","domain":"instagram.com"}]')
        return buffer.getvalue()

    async def exercise():
        pool = CookiePool(config)
        values = [parse_cookies(raw, "instagram") for raw in cookie_documents(archive())]
        for item in values:
            pool.save("instagram", item)
        assert len(pool.paths("instagram")) == 2
        pool.toggle_mode()
        attempted = []

        async def process(path):
            if path is None:
                attempted.append("anonymous")
                raise DownloadError("err_ig_login")
            attempted.append(path.read_text())
            path.write_text("modified only in private jar")
            if len(attempted) == 2:
                raise DownloadError("err_ig_login")
            return True

        assert await pool.attempt("instagram", process)
        assert attempted[0] == "anonymous"
        assert len(attempted) == 3
        assert attempted[1] != attempted[2]
        assert [path.stat().st_mode & 0o777 for path in pool.paths("instagram")] == [0o600, 0o600]
        assert not any("modified" in path.read_text() for path in pool.paths("instagram"))
        with pytest.raises(CookieError):
            parse_cookies('[{"name":"sessionid","value":"x","domain":"notinstagram.com"}]', "instagram")

    asyncio.run(exercise())


def test_community_post_exact_match_and_attachment_filter():
    identity = "Ug000000000"
    assert youtube_post_id("https://youtube.com/post/" + identity) == identity
    yours = {"postId": identity, "contentText": {"runs": [{"text": "Sample post"}]},
             "backstageAttachment": {"backstageImageRenderer": {"image": {
                 "thumbnails": [{"url": "https://yt3.ggpht.com/image", "width": 120},
                                {"url": "https://unrelated.example/image", "width": 999}],
             }}}}
    data = {"posts": [{"backstagePostRenderer": {"postId": "another"}},
                      {"backstagePostRenderer": yours}]}
    page = "var ytInitialData = " + json.dumps(data) + ";"
    post = parse_post(page, identity)
    assert post.text == "Sample post"
    assert post.images == ["https://yt3.ggpht.com/image"]
    with pytest.raises(DownloadError):
        parse_post(page, "unmatched")


def test_signed_backups_restore_and_rebaseline(config, tmp_path):
    async def setup():
        db = Database(config.database_path)
        await db.connect()
        await db.set_setting("setting", "old value")
        await db.gallery_set("token", {"x": 1}, 9999999999)
        await db.close()

    asyncio.run(setup())
    out = tmp_path / "archive"
    out.mkdir()
    archive = create_backup(config, out)
    with sqlite3.connect(config.database_path) as db:
        db.execute("UPDATE settings SET value='new value' WHERE key='setting'")
    wrong = replace(config, bot_token="123456:different-secret")
    with pytest.raises(BackupError):
        restore(wrong, archive)
    previous = restore(config, archive)
    with sqlite3.connect(previous) as db:
        assert db.execute("SELECT value FROM settings WHERE key='setting'").fetchone()[0] == "new value"
    with sqlite3.connect(config.database_path) as db:
        assert db.execute("SELECT value FROM settings WHERE key='setting'").fetchone()[0] == "old value"
        assert db.execute("SELECT COUNT(*) FROM galleries").fetchone()[0] == 0


def test_adult_services_require_enable_and_authorization(config):
    async def exercise():
        db = Database(config.database_path)
        await db.connect()
        try:
            assert adult_video(Platform.PORNHUB, "https://pornhub.com/embed/1234") == (
                "https://www.pornhub.com/view_video.php?viewkey=1234"
            )
            assert adult_video(Platform.XVIDEOS, "https://xvideos.com/?k=search") is None
            assert not await adult_allowed(db, config, "pornhub", 20, 20)
            await db.set_setting("adult:pornhub", "on")
            assert await adult_allowed(db, config, "pornhub", 20, 20)
            assert not await adult_allowed(db, config, "pornhub", 21, 21)
        finally:
            await db.close()

    asyncio.run(exercise())


def test_zip_packages_respect_limit(tmp_path):
    files = []
    for index in range(3):
        path = tmp_path / f"{index}.mp3"
        path.write_bytes(b"a" * 3000)
        files.append(path)
    packs = zip_packs(files, tmp_path, 10_000)
    assert len(packs) == 3
    assert all(pack.stat().st_size <= 10_000 for pack in packs)
    assert [zipfile.ZipFile(pack).namelist() for pack in packs] == [["01-0.mp3"], ["01-1.mp3"], ["01-2.mp3"]]


def test_group_gallery_and_music_commands_use_normal_dispatch(config, monkeypatch):
    async def exercise():
        db = Database(config.database_path)
        await db.connect()
        downloader = Downloader(config)
        design = Design(db)
        chat = {"id": -100123, "type": "supergroup", "title": "Test", "is_forum": True}
        person = {"id": 20, "is_bot": False, "first_name": "Test"}
        stranger = {"id": 21, "is_bot": False, "first_name": "Someone"}
        requests = []
        records = {}

        async def telegram(request):
            method = request.match_info["method"]
            fields = await request.post()
            call = dict(fields)
            requests.append((method, call))
            if method == "getMe":
                return web.json_response({"ok": True, "result": {
                    "id": 123456, "is_bot": True, "first_name": "Fixture", "username": "fixture_bot",
                }})
            if method in {"sendMessage", "sendPhoto", "editMessageMedia", "editMessageText"}:
                message_id = int(fields.get("message_id") or (100 + len(requests)))
                data = {"message_id": message_id, "date": 1, "chat": chat,
                        "message_thread_id": 123, "is_topic_message": True}
                if method in {"sendPhoto", "editMessageMedia"}:
                    data.update(photo=[{"file_id": f"file-{len(requests)}", "file_unique_id": "test",
                                        "width": 100, "height": 100}])
                else:
                    data["text"] = fields["text"]
                if fields.get("reply_markup"):
                    data["reply_markup"] = json.loads(fields["reply_markup"])
                records[message_id] = data
                return web.json_response({"ok": True, "result": data})
            return web.json_response({"ok": True, "result": True})

        async def media(job, directory, progress=None):
            assert job.url == "https://x.com/i/status/123"
            images = [directory / f"{index}.jpg" for index in range(2)]
            for image in images:
                image.write_bytes(b"fixture")
            return [MediaFile(image, "photo") for image in images]

        async def search(self, query, artist=False):
            assert query == "test artist"
            return Catalog("Test artist", [Choice("Fixture title", Job(
                Platform.SOUNDCLOUD, "https://soundcloud.com/test/title", "test", audio=True,
            ))], False)

        monkeypatch.setattr(downloader, "run", media)
        monkeypatch.setattr(MusicCatalog, "search", search)
        app = web.Application()
        app.router.add_post("/bot123456:test-secret/{method}", telegram)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        session = AiohttpSession(api=TelegramAPIServer.from_base(base_url, is_local=True))
        bot = Bot(config.bot_token, session=session, default=DefaultBotProperties(parse_mode="HTML"))
        dispatcher = Dispatcher(db=db, downloader=downloader, config=config, design=design,
                                bot_username="fixture_bot", force_join=ForceJoinMiddleware(config, db))
        dispatcher.include_router(setup_routers())

        def msg(text, message_id):
            return {"message_id": message_id, "date": 1, "chat": chat, "from": person,
                    "is_topic_message": True, "message_thread_id": 123, "text": text}

        async def feed(entity):
            data = {"update_id": len(requests) + 1, **entity}
            await dispatcher.feed_update(bot, Update.model_validate(data, context={"bot": bot}))

        try:
            await feed({"message": msg("https://x.com/member/status/123", 1)})
            assert [method for method, _ in requests].count("sendPhoto") == 1
            assert next(fields for method, fields in requests if method == "sendPhoto")["message_thread_id"] == "123"
            first = next(record for record in records.values() if "photo" in record)
            button = first["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            assert button.startswith("sl|")

            async def turn(user, value):
                await feed({"callback_query": {"id": str(len(requests)), "from": user,
                                               "chat_instance": "test", "message": first, "data": value}})

            token = button.split("|")[1]
            assert (await db.gallery_get(token))[0]["index"] == 0
            await turn(stranger, button)
            assert not any(method == "editMessageMedia" for method, _ in requests)
            await turn(person, button)
            await turn(person, button)  # old revision cannot turn the same slide twice
            assert [method for method, _ in requests].count("editMessageMedia") == 1
            assert (await db.gallery_get(token))[0]["index"] == 1

            await feed({"message": msg("/music@fixture_bot test artist", 2)})
            assert any(method == "editMessageText" and "Fixture title" in fields.get("reply_markup", "")
                       for method, fields in requests)
            before = len(requests)
            await feed({"message": msg("/download@some_other_bot https://x.com/member/status/123", 3)})
            assert len(requests) == before
        finally:
            await bot.session.close()
            await db.close()
            await runner.cleanup()

    asyncio.run(exercise())


@pytest.mark.parametrize("preserve,extension", [(False, ".mp3"), (True, ".m4a")])
def test_real_ytdlp_audio_processing(config, tmp_path, preserve, extension):
    source = tmp_path / "fixture.m4a"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "sine=frequency=450:duration=1", "-c:a", "aac", str(source)], check=True)

    async def exercise():
        async def audio(request):
            return web.FileResponse(source)
        app = web.Application()
        app.router.add_get("/fixture.m4a", audio)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        destination = tmp_path / "result"
        destination.mkdir()
        try:
            url = f"http://127.0.0.1:{runner.addresses[0][1]}/fixture.m4a"
            files = await YtDlp(config).download(url, "soundcloud", destination, audio=True,
                                                preserve_audio=preserve)
            assert files[0].kind == "audio"
            assert files[0].path.suffix == extension
        finally:
            await runner.cleanup()

    asyncio.run(exercise())


def test_radio_encoder_emits_audio_video_and_cleans_workspace(config, tmp_path):
    source = tmp_path / "tone.wav"
    output = tmp_path / "station.flv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "sine=frequency=450:duration=5", str(source)], check=True)

    async def exercise():
        downloader = Downloader(config)
        radio = Radio({}, downloader)
        station = Station()
        station.queue.append(Job(Platform.YOUTUBE, "https://youtu.be/abcdefghijk", "radio-test", audio=True))

        async def prepare(job, directory):
            return source

        radio.prepare = prepare
        task = asyncio.create_task(radio.stream(str(output), station))
        try:
            async with asyncio.timeout(8):
                while station.seconds < 2:
                    await asyncio.sleep(0.05)
            assert not station.error
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert list(config.download_dir.iterdir()) == []
        probe = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                                         "-of", "csv=p=0", str(output)], text=True)
        assert set(probe.splitlines()) == {"audio", "video"}

    asyncio.run(exercise())


def test_host_update_request_is_bound_to_owner_message_and_time(config):
    import time

    from bot.services.updates import signature, verified

    request = {
        "id": "a" * 32, "owner": 20, "chat": -1001, "message": 7, "created": int(time.time()),
    }
    request["signature"] = signature(request, config.bot_token)
    assert verified(request, config.bot_token, {20})
    assert not verified(request, config.bot_token, {21})
    assert not verified({**request, "message": 8}, config.bot_token, {20})
    request["created"] -= 601
    request["signature"] = signature(request, config.bot_token)
    assert not verified(request, config.bot_token, {20})
