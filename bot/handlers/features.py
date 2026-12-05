"""Private controls for optional download and delivery behavior."""
from __future__ import annotations

from aiogram import F
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..database import Database
from ..platforms import PLATFORM_LABELS
from ..services.radio import Radio
from ..ui.texts import GALLERY_PLATFORMS
from .admin import admin_router, button
from .design import show
from .gallery import GALLERY_MODES, gallery_mode

router = admin_router("features")
MODE_LABELS = ("آلبوم تلگرام", "نمایش اسلایدی", "مقالهٔ عمومی")
REACTIONS = ("👾", "🔥", "👍", "❤️", "🎉", "off")
PLATFORMS = {platform.value: platform for platform in GALLERY_PLATFORMS}


async def feature_view(db: Database):
    groups = await db.get_setting("feature:groups") != "off"
    reactions = await db.get_setting("feature:reactions") != "off"
    posts = await db.get_setting("feature:youtube_posts") == "on"
    checkers = await db.get_setting("feature:checkers") == "on"
    checker_public = await db.get_setting("feature:checker_public") == "on"
    media = await db.get_setting("reaction:media") or "👾"
    music = await db.get_setting("reaction:music") or "🔥"
    missing = await db.get_setting("reaction:missing") or "off"
    invalid = await db.get_setting("reaction:invalid") or "off"
    radio_access = await db.get_setting("feature:radio_access")
    if not radio_access:
        radio_access = "chat" if await db.get_setting("feature:radio_public") == "on" else "bot"
    radio_access_label = {"bot": "مدیران ربات", "chat": "مدیران گروه", "everyone": "اعضا"}.get(radio_access, "مدیران ربات")
    radio_enabled = await db.get_setting("feature:radio") != "off"
    interval = await db.get_setting("checker:interval") or "5"
    rows = [
        [button(f"{'✅' if groups else '❌'} دانلود در گروه‌ها", "ft|groups"),
         button(f"{'✅' if reactions else '❌'} واکنش به لینک", "ft|reactions")],
        [button(f"واکنش لینک · {media}", "ft|emoji|media"),
         button(f"واکنش موسیقی · {music}", "ft|emoji|music")],
        [button(f"پیام بدون لینک · {missing}", "ft|emoji|missing"),
         button(f"لینک نامعتبر · {invalid}", "ft|emoji|invalid")],
        [button(f"{'✅' if posts else '❌'} پست‌های یوتیوب", "ft|youtube_posts"),
         button(f"{'✅' if radio_enabled else '❌'} رادیو", "ft|radio")],
        [button(f"دسترسی رادیو · {radio_access_label}", "ft|radio_access")],
        [button("☑️ عضویت اجباری", "membership|home"), button("🔞 سرویس‌های ۱۸+", "adult|home")],
        [button(f"{'✅' if checkers else '❌'} چکرها", "ft|checkers"),
         button(f"{'✅' if checker_public else '❌'} چکر برای همه", "ft|checker_public")],
        [button(f"فاصلهٔ چکر · {interval} دقیقه", "ft|interval")],
    ]
    for service, platform in PLATFORMS.items():
        mode = await gallery_mode(db, platform)
        label = MODE_LABELS[GALLERY_MODES.index(mode)]
        source = await db.get_setting(f"gallery:{service}:source") == "on"
        rows.append([button(f"{PLATFORM_LABELS[platform]} · {label}", f"ft|mode|{service}"),
                     button(f"{'✅' if source else '❌'} منبع", f"ft|source|{service}")])
    rows.append([button("🔙 بازگشت", "admin|home")])
    return "⚙️ <b>قابلیت‌ها و روش ارسال</b>", InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("ft|"))
async def features(callback: CallbackQuery, db: Database, radio: Radio | None = None) -> None:
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("این بخش را در پی‌وی باز کنید.", show_alert=True)
        return
    _, action, *args = (callback.data or "").split("|")
    service = args[0] if args else ""
    await callback.answer()
    if action in {"groups", "reactions", "youtube_posts", "checkers", "checker_public", "radio"}:
        key = f"feature:{action}"
        default = "on" if action in {"groups", "reactions", "radio"} else "off"
        value = await db.get_setting(key) or default
        await db.set_setting(key, "off" if value == "on" else "on")
        if action == "radio" and value == "on" and radio:
            await radio.close()
    elif action == "radio_access":
        choices = ("bot", "chat", "everyone")
        current = await db.get_setting("feature:radio_access")
        if not current:
            current = "chat" if await db.get_setting("feature:radio_public") == "on" else "bot"
        await db.set_setting("feature:radio_access", choices[(choices.index(current) + 1) % len(choices)])
    elif action == "interval":
        choices = (1, 2, 5, 10, 15, 30, 60)
        if service.isdecimal() and int(service) in choices:
            await db.set_setting("checker:interval", service)
        else:
            rows = [[button(f"{n} دقیقه", f"ft|interval|{n}") for n in choices[start:start + 3]]
                    for start in range(0, len(choices), 3)]
            rows.append([button("🔙 بازگشت", "ft|home")])
            await show(callback, "فاصلهٔ بررسی چکرها", InlineKeyboardMarkup(inline_keyboard=rows))
            return
    elif action == "emoji" and service in {"media", "music", "missing", "invalid"}:
        key = f"reaction:{service}"
        value = await db.get_setting(key) or {"media": "👾", "music": "🔥"}.get(service, "off")
        index = REACTIONS.index(value) if value in REACTIONS else 0
        await db.set_setting(key, REACTIONS[(index + 1) % len(REACTIONS)])
    elif action == "mode" and service in PLATFORMS:
        mode = await gallery_mode(db, PLATFORMS[service])
        candidate = GALLERY_MODES[(GALLERY_MODES.index(mode) + 1) % len(GALLERY_MODES)]
        if candidate == "article":
            await show(callback, "فایل‌های پست برای ساخت مقاله روی میزبان عمومی منتشر می‌شوند. "
                       "این تنظیم روی فایل‌های دریافتی با کوکی هم اعمال می‌شود.",
                       InlineKeyboardMarkup(inline_keyboard=[
                           [button("تأیید انتشار عمومی", f"ft|article|{service}", "danger")],
                           [button("انتخاب آلبوم تلگرام", f"ft|album|{service}")],
                           [button("🔙 بازگشت", "ft|home")],
                       ]))
            return
        await db.set_setting(f"gallery:{service}:mode", candidate)
    elif action in {"article", "album"} and service in PLATFORMS:
        await db.set_setting(f"gallery:{service}:mode", action)
    elif action == "source" and service in PLATFORMS:
        key = f"gallery:{service}:source"
        await db.set_setting(key, "off" if await db.get_setting(key) == "on" else "on")
    await show(callback, *(await feature_view(db)))
