"""🍪 Cookie manager (admins only).

Instagram (and often YouTube) refuse downloads from server IPs unless the
request comes from a logged-in account. The admin exports the cookies of an
account from a browser and sends the file here; no server access is needed."""
from __future__ import annotations

import html
import io
import time

from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError

from aiogram import Bot, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message

from ..services.cookies import MAX_ARCHIVE_BYTES, CookieError, CookiePool, cookie_documents, parse_cookies
from ..services.downloader import Downloader
from ..utils import TTLStore
from .admin import admin_router, button
from .design import show

router = admin_router("cookies")

PLATFORMS = {"instagram": "📸 اینستاگرام", "youtube": "▶️ یوتیوب",
             "pinterest": "📌 پینترست", "soundcloud": "☁️ ساندکلود",
             "tiktok": "🎵 تیک‌تاک", "twitter": "𝕏 X",
             "instagram_stories": "📲 استوری اینستاگرام",
             "instagram_checker": "👁 چکر اینستاگرام", "youtube_checker": "👁 چکر یوتیوب"}
GUIDE = (
    "❓ <b>آموزش تهیه کوکی (فقط چند دقیقه)</b>\n\n"
    "کوکی یعنی «ورود به حساب». ربات با آن مثل یک کاربر واردشده دانلود می‌کند.\n"
    "⚠️ حتما از یک <b>حساب فرعی</b> استفاده کنید، نه حساب اصلی خودتان.\n\n"
    "💻 <b>با کامپیوتر (کروم یا فایرفاکس):</b>\n"
    "1️⃣ افزونه <b>Get cookies.txt LOCALLY</b> را نصب کنید.\n"
    "2️⃣ به instagram.com (یا youtube.com) بروید و وارد حساب شوید.\n"
    "3️⃣ روی آیکن افزونه بزنید و <b>Export</b> را بزنید.\n"
    "4️⃣ فایل دانلود شده را همینجا برای ربات بفرستید.\n\n"
    "📱 <b>با گوشی اندروید:</b>\n"
    "1️⃣ مرورگر <b>Firefox</b> را نصب کنید و از بخش Add-ons افزونه <b>Cookie-Editor</b> را اضافه کنید.\n"
    "2️⃣ در فایرفاکس وارد instagram.com شوید و وارد حساب شوید.\n"
    "3️⃣ از منوی فایرفاکس، Cookie-Editor را باز کنید ← <b>Export</b> ← <b>JSON</b> "
    "(در کلیپ‌بورد کپی می‌شود).\n"
    "4️⃣ متن کپی شده را همینجا برای ربات بفرستید (Paste).\n\n"
    "✅ ربات خودش فرمت را تشخیص می‌دهد و فقط کوکی‌های همان سایت را نگه می‌دارد.\n"
    "🔄 اگر بعدا دوباره خطا آمد، کوکی منقضی شده؛ همین کار را تکرار کنید. "
    "ربات خودش به ادمین‌ها خبر می‌دهد."
)


class CookieForm(StatesGroup):
    upload = State()


# Short-lived references bind destructive actions to the exact file shown.
cookie_refs = TTLStore(ttl=600)
cookie_confirmations = TTLStore(ttl=120)


def status_view(pool: CookiePool) -> tuple[str, InlineKeyboardMarkup]:
    rows = [
        [button(f"{name} ({len(pool.paths(platform))})", f"ck|list|{platform}")]
        for platform, name in PLATFORMS.items()
    ]
    mode = "فقط در صورت نیاز" if pool.fallback_only() else "همیشه با کوکی"
    rows.append([button(f"🔁 {mode}", "ck|mode", "primary")])
    rows.append([button("🩺 وضعیت و هشدار", "cookiehealth|home"),
                 button("❓ آموزش تهیه کوکی", "ck|help", "primary")])
    rows.append([button("🔙 بازگشت", "admin|home")])
    return "🍪 <b>کوکی‌های سرویس‌ها</b>", InlineKeyboardMarkup(inline_keyboard=rows)


def platform_view(pool: CookiePool, platform: str, owner: int):
    rows = [[button("📤 افزودن کوکی", f"ck|up|{platform}", "success")]]
    now = time.monotonic()
    for index, path in enumerate(pool.paths(platform), 1):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        token = cookie_refs.put((owner, platform, path, info.st_ino, info.st_mtime_ns))
        label = "خطای اخیر" if pool.rejected.get(path, 0) > now else "ذخیره‌شده"
        rows.append([button(f"📄 {index} · {label}", f"ck|get|{token}"),
                     button("🗑 حذف", f"ck|ask|{token}", "danger")])
    rows.append([button("🔙 بازگشت", "ck|home")])
    return PLATFORMS[platform], InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("cookies"))
async def cookies_command(message: Message, downloader: Downloader, state: FSMContext) -> None:
    await state.clear()
    text, markup = status_view(downloader.cookies)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("ck|"))
async def on_cookies(callback: CallbackQuery, downloader: Downloader, state: FSMContext) -> None:
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await callback.answer("مدیریت کوکی فقط در گفت‌وگوی خصوصی انجام می‌شود.", show_alert=True)
        return
    _, action, *args = (callback.data or "").split("|")
    value = args[0] if args else ""
    pool = downloader.cookies
    owner = callback.from_user.id
    await callback.answer()
    if action in {"home", "mode"}:
        if action == "mode":
            pool.toggle_mode()
        await state.clear()
        await show(callback, *status_view(pool))
    elif action == "help":
        await show(callback, GUIDE, InlineKeyboardMarkup(inline_keyboard=[
            [button("🔙 بازگشت", "ck|home")]]))
    elif action == "list" and value in PLATFORMS:
        await state.clear()
        await show(callback, *platform_view(pool, value, owner))
    elif action == "up" and value in PLATFORMS:
        await state.set_state(CookieForm.upload)
        await state.update_data(platform=value)
        await message.answer(
            f"📤 کوکی {PLATFORMS[value]} را به‌صورت متن، TXT، JSON یا فایل ZIP بفرستید. "
            "می‌توانید چند فایل پشت سر هم ارسال کنید. برای پایان /cancel را بزنید.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [button("🔙 بازگشت", f"ck|list|{value}")]]))
    elif action in {"get", "ask", "del"} and (ref := (cookie_confirmations if action == "del" else cookie_refs).get(value)):
        allowed, platform, path, inode, modified = ref
        if allowed != owner:
            return
        try:
            info = path.stat()
        except FileNotFoundError:
            info = None
        if info is None or (info.st_ino, info.st_mtime_ns) != (inode, modified):
            await show(callback, *platform_view(pool, platform, owner))
        elif action == "ask":
            confirmation = cookie_confirmations.put(ref)
            cookie_refs.pop(value)
            await show(callback, "این حساب حذف شود؟", InlineKeyboardMarkup(inline_keyboard=[
                [button("حذف حساب", f"ck|del|{confirmation}", "danger")],
                [button("🔙 بازگشت", f"ck|list|{platform}")]]))
        elif action == "del":
            cookie_confirmations.pop(value)
            pool.delete(path)
            await show(callback, *platform_view(pool, platform, owner))
        else:
            await message.answer_document(
                BufferedInputFile(path.read_bytes(), filename=f"{platform}.txt"),
                protect_content=True,
            )


@router.message(CookieForm.upload, F.chat.type == ChatType.PRIVATE)
async def got_cookies(message: Message, bot: Bot, downloader: Downloader, state: FSMContext) -> None:
    platform = (await state.get_data()).get("platform")
    if platform not in PLATFORMS:
        await state.clear()
        return
    if message.document:
        if (message.document.file_size or 0) > MAX_ARCHIVE_BYTES:
            await message.answer("⚠️ حجم فایل بیشتر از پنج مگابایت است.")
            return
        buffer = io.BytesIO()
        await bot.download(message.document, destination=buffer)
        data = buffer.getvalue()
    elif message.text:
        data = message.text.encode()
    else:
        await message.answer("⚠️ فایل یا متن کوکی را بفرستید. لغو /cancel")
        return
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    try:
        documents = cookie_documents(data)
    except CookieError as exc:
        await message.answer(f"❌ {html.escape(str(exc))}")
        return
    saved = guests = 0
    failures = []
    for index, raw in enumerate(documents, 1):
        try:
            parsed = parse_cookies(raw, platform)
            downloader.cookies.save(platform, parsed)
            saved += 1
            guests += not parsed.has_session
        except CookieError as exc:
            failures.append(f"▫️ {index} · {html.escape(str(exc))}")
    summary = f"✅ ذخیره شد: {saved} · بدون نشست ورود: {guests}"
    text, keyboard = platform_view(downloader.cookies, platform, message.from_user.id)
    await show(message, "\n".join([text, summary, *failures]), keyboard)
