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
    jar = config.cookies_dir / "instagram" / "sample.txt"
    jar.parent.mkdir(parents=True)
    jar.write_text("original cookie")
    archive = create_backup(config, out)
    jar.write_text("changed cookie")
    with sqlite3.connect(config.database_path) as db:
        db.execute("UPDATE settings SET value='new value' WHERE key='setting'")
    wrong = replace(config, database_path=tmp_path / "other-install" / "bot.db")
    with pytest.raises(BackupError):
        restore(wrong, archive)
    # Backups follow the installation's signing key across a Telegram token rotation.
    previous = restore(replace(config, bot_token="123456:different-secret"), archive)
    assert jar.read_text() == "original cookie"
    assert (previous.with_suffix(".cookies") / "instagram" / jar.name).read_text() == "changed cookie"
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
    from functools import partial

    from bot.handlers.download import process_ticket
    from bot.services.queue import DownloadQueue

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
        force_join = ForceJoinMiddleware(config, db)
        queue = DownloadQueue(db)
        dispatcher = Dispatcher(db=db, downloader=downloader, config=config, design=design,
                                bot_username="fixture_bot", force_join=force_join, download_queue=queue)
        dispatcher.include_router(setup_routers())
        worker = asyncio.create_task(queue.work("media", partial(
            process_ticket, bot=bot, config=config, db=db, design=design, downloader=downloader,
            force_join=force_join, bot_username="fixture_bot",
        )))

        def msg(text, message_id):
            return {"message_id": message_id, "date": 1, "chat": chat, "from": person,
                    "is_topic_message": True, "message_thread_id": 123, "text": text}

        async def feed(entity):
            data = {"update_id": len(requests) + 1, **entity}
            await dispatcher.feed_update(bot, Update.model_validate(data, context={"bot": bot}))

        try:
            await feed({"message": msg("https://x.com/member/status/123", 1)})
            async with asyncio.timeout(5):
                while await db.has_pending_download(person["id"]):
                    await asyncio.sleep(.01)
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
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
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



def test_download_queue_recovers_only_unclaimed_jobs(config):
    from bot.services.queue import DownloadQueue

    async def exercise():
        first = Database(config.database_path)
        await first.connect()
        queue = DownloadQueue(first)
        assert await queue.enqueue("media", 20, -123, 80, {"url": "one"}) == "queued"
        assert await queue.enqueue("inspect", 20, -123, 81, {"url": "duplicate"}) == "busy"
        assert await queue.enqueue("inspect", 21, -123, 82, {"url": "two"}) == "queued"
        assert (await queue.claim("media"))[1:4] == (20, -123, 80)
        await first.close()

        restarted = Database(config.database_path)
        await restarted.connect()
        try:
            queue = DownloadQueue(restarted)
            assert [(chat, message) for chat, message, _ in await queue.recover()] == [(-123, 80)]
            assert await queue.claim("media") is None
            assert (await queue.claim("inspect"))[1:4] == (21, -123, 82)
        finally:
            await restarted.close()

    asyncio.run(exercise())


def test_radio_keeps_pending_jobs_and_playback_mode(config):
    address = "rtmps://example.rtmp.t.me/s/fixture_key"
    downloader = Downloader(config)
    bot_radio = Radio({}, downloader, persistent=True)
    bot_radio.configure(-1000, address)
    track = Job(Platform.YOUTUBE, "https://youtu.be/abcdefghijk", "radio-test", audio=True)
    assert bot_radio.add(-1000, [track])
    station = bot_radio.stations[-1000]
    station.mode = "repeat_all"
    station.current = station.take_next()
    station.on_change()

    restarted = Radio({}, downloader, persistent=True)
    assert restarted.targets[-1000] == address
    assert restarted.stations[-1000].mode == "repeat_all"
    assert restarted.stations[-1000].queue[0] == track
    assert oct((restarted.directory / "key--1000.json").stat().st_mode & 0o777) == "0o600"


def test_tikporn_parser_only_reads_the_requested_video(tmp_path):
    import httpx

    from bot.services.tikporn import PlayerPage, format_info

    page = PlayerPage("410")
    page.feed("""
      <title>Neutral test</title>
      <video poster="https://image-cdn.tik.porn/video/set/411/poster.jpg">
        <source src="https://video-cdn.tik.porn/wrong.mp4">
      </video>
      <video poster="https://image-cdn.tik.porn/video/set/410/poster.jpg">
        <source src="https://video-cdn.tik.porn/fixture.mp4?exp=1">
        <source src="https://other.invalid/foreign.mp4">
      </video>
    """)
    assert page.sources == ["https://video-cdn.tik.porn/fixture.mp4?exp=1"]

    path = tmp_path / "fixture.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "color=c=blue:s=240x426:r=5:d=1", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(path)], check=True)
    raw = path.read_bytes()
    packets = []

    def fixture(request):
        start, stop = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
        stop = min(stop, len(raw) - 1)
        packets.append((start, stop))
        return httpx.Response(206, stream=httpx.ByteStream(raw[start:stop + 1]),
                              headers={"Content-Range": f"bytes {start}-{stop}/{len(raw)}"})

    with httpx.Client(transport=httpx.MockTransport(fixture)) as client:
        info = format_info(client, page.sources[0])
    assert info["height"] == 240
    assert info["acodec"] == "mp4a"
    assert 0.8 <= info["duration"] <= 1.2
    assert sum(stop - start + 1 for start, stop in packets) < len(raw)


def test_native_search_requires_official_host_and_canonical_video():
    from bot.services.adult_catalog import SearchPage, query_from_link

    assert query_from_link(Platform.XNXX, "https://www.xnxx.com/search/test%20fixture") == "test fixture"
    assert query_from_link(Platform.XVIDEOS, "https://www.xvideos.com/?k=test+fixture") == "test fixture"
    assert query_from_link(Platform.XVIDEOS, "https://www.xvideos.com.invalid/?k=x") is None
    page = SearchPage("https://www.xvideos.com", Platform.XVIDEOS)
    page.feed("""<a href="/video.abc/example">Example</a>
      <a href="https://example.invalid/video.abc/example">Other domain</a>""")
    assert list(page.entries.values()) == ["Example"]


def test_host_update_recovers_previous_checkout_after_failed_health(tmp_path, monkeypatch):
    from bot.services.updates import PENDING, Maintenance

    source = tmp_path / "upstream"
    checkout = tmp_path / "installed"
    source.mkdir()

    def git(root, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=root, text=True, stderr=subprocess.DEVNULL,
        ).strip()

    git(source, "init", "-b", "main")
    tracked = source / "app"
    tracked.write_text("before")
    git(source, "add", "app")
    git(source, "commit", "-m", "old code")
    old = git(source, "rev-parse", "HEAD")
    git(tmp_path, "clone", str(source), str(checkout))
    tracked.write_text("after")
    git(source, "commit", "-am", "new code")
    (checkout / ".install-mode").write_text("INSTALL_MODE=native")
    data = checkout / "data"
    data.mkdir()
    with sqlite3.connect(data / "bot.db") as db:
        db.execute("CREATE TABLE fixture (value)")
        db.execute("INSERT INTO fixture VALUES ('old data')")
    maintenance = Maintenance(checkout)
    started = []

    def start():
        started.append((checkout / "app").read_text())
        if len(started) == 1:
            with sqlite3.connect(data / "bot.db") as db:
                db.execute("UPDATE fixture SET value='migration'")
            raise RuntimeError("health check failed")

    monkeypatch.setattr(maintenance, "start", start)
    monkeypatch.setattr(maintenance, "stop", lambda: None)
    monkeypatch.setattr(maintenance, "build", lambda: None)
    with pytest.raises(RuntimeError, match="health check"):
        maintenance.update({"id": "a" * 32})
    assert (maintenance.private / PENDING).is_file()
    maintenance.recover()
    assert started == ["after", "before"]
    assert git(checkout, "rev-parse", "HEAD") == old
    assert git(checkout, "symbolic-ref", "--short", "HEAD") == "main"
    with sqlite3.connect(data / "bot.db") as db:
        assert db.execute("SELECT value FROM fixture").fetchone()[0] == "old data"
    assert not (maintenance.private / PENDING).exists()


def test_second_bot_delivers_once_to_the_original_account(config, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit

    from bot.services.handoff import AdultHandoff

    async def exercise():
        db = Database(config.database_path)
        await db.connect()
        try:
            await db.set_setting("adult:pornhub", "on")
            await db.set_setting("adult:handoff", "on")
            bot = SimpleNamespace(id=71)
            delivery = AdultHandoff(bot, bot, "fixturebot", db, config, ForceJoinMiddleware(config, db))
            urls = []
            uploads = []

            class Status:
                chat_id, message_id, is_caption, keep = -100, 100, False, False

                async def set(self, text, buttons):
                    urls.append(buttons.inline_keyboard[0][0].url)

            async def upload(bot, chat, item, caption, reply):
                uploads.append(chat)
                return SimpleNamespace(chat=SimpleNamespace(id=chat), message_id=900)
            monkeypatch.setattr("bot.services.handoff.send_single", upload)

            async def message(user):
                async def answer(text):
                    pass
                return SimpleNamespace(from_user=SimpleNamespace(id=user),
                                       chat=SimpleNamespace(type="private", id=user), answer=answer)

            neutral = tmp_path / "fixture.mp4"
            neutral.write_bytes(b"fixture")
            status = Status()
            await delivery.offer(MediaFile(neutral, "video"), status, 20, "pornhub", "Neutral", True, 30)
            token = parse_qs(urlsplit(urls[0]).query)["start"][0]
            args = SimpleNamespace(args=token)
            await delivery.claim(await message(21), args)
            await asyncio.gather(delivery.claim(await message(20), args), delivery.claim(await message(20), args))
            assert uploads == [20]
            assert status.keep
            assert not (delivery.root / token).exists()
            async with db.db.execute("SELECT bot_id FROM timed_deletes WHERE message=900") as cur:
                assert await cur.fetchone() == (71,)
        finally:
            await db.close()

    asyncio.run(exercise())


def test_youtube_quality_menu_is_restorable_and_keeps_message_identity(config, monkeypatch):
    from types import SimpleNamespace

    from bot.handlers.download import show_youtube_menu, youtube_request, youtube_requests
    from bot.progress import StatusMessage

    async def exercise():
        db = Database(config.database_path)
        await db.connect()
        try:
            design = Design(db)
            downloader = Downloader(config)
            url = "https://www.youtube.com/watch?v=abcdefghijk"
            edits = []

            class Telegram:
                async def edit_message_media(self, **kwargs):
                    edits.append(kwargs)

            async def extract(*args, **kwargs):
                return {"id": "abcdefghijk", "title": "Neutral sample", "webpage_url": url,
                        "duration": 12, "formats": [
                            {"vcodec": "avc1", "acodec": "aac", "height": 2160, "filesize": 4096},
                        ]}
            monkeypatch.setattr(downloader.ytdlp, "extract", extract)
            bot = Telegram()
            status = StatusMessage(bot, design, -100, 345, thread_id=27, service="youtube")
            source = SimpleNamespace(chat=SimpleNamespace(id=-100), from_user=SimpleNamespace(id=20),
                                     message_id=100, message_thread_id=27)
            await show_youtube_menu(source, bot, status, url, config, design, downloader, db=db)
            assert edits[0]["message_id"] == 345
            rows = edits[0]["reply_markup"].inline_keyboard
            token = next(action.callback_data.split("|")[1] for row in rows for action in row if
                         action.callback_data.endswith("|v2160"))
            youtube_requests.pop(token)
            menu = youtube_request(await db.load_quality_menu(token))
            assert menu.menu_id == 345 and menu.thread_id == 27 and menu.user_id == 20
            assert menu.qualities == {2160: 4096}
        finally:
            await db.close()

    asyncio.run(exercise())


def test_beeg_playback_uses_numeric_api_id_and_rejects_foreign_manifest(monkeypatch):
    from yt_dlp.utils import ExtractorError

    from bot.services.beeg import BeegPlaybackIE

    plugin = BeegPlaybackIE()
    addresses = []
    response = ["/asset/master.m3u8"]

    def read_json(url, video_id, **kwargs):
        addresses.append(url)
        assert kwargs["headers"]["Origin"] == "https://beeg.com"
        return {"file": {"id": "12", "stuff": {"sf_name": "Neutral sample"}, "fl_duration": 5},
                "fc_facts": [{"fc_thumbs": [2]}]}

    def read_page(url, video_id, **kwargs):
        addresses.append(url)
        return response[0]

    def read_playlist(url, video_id, **kwargs):
        assert url == "https://video.externulls.com/asset/master.m3u8"
        return [{"height": 360}]

    monkeypatch.setattr(plugin, "_download_json", read_json)
    monkeypatch.setattr(plugin, "_download_webpage", read_page)
    monkeypatch.setattr(plugin, "_extract_m3u8_formats", read_playlist)
    result = plugin._real_extract("https://www.beeg.com/-0012")
    assert result["id"] == "0012"
    assert result["thumbnail"] == "https://thumbs.externulls.com/videos/12/2.webp?w=640"
    assert all(address.endswith("/12") for address in addresses)
    response[0] = "https://different.invalid/asset/master.m3u8"
    with pytest.raises(ExtractorError):
        plugin._real_extract("https://www.beeg.com/-0012")
