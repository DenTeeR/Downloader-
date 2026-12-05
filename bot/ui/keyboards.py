"""Default buttons and layouts of every keyboard. Admins can change each
button's label, color, premium-emoji icon, position and visibility, and add
their own link buttons or buttons that open custom pages."""
from __future__ import annotations

from ..platforms import ADULT_PLATFORMS, PLATFORM_LABELS, Platform
from .texts import GALLERY_PLATFORMS
from .specs import ButtonSpec, KeyboardSpec

QUALITY_NAMES = {2160: "2160p 4K", 1440: "1440p 2K", 1080: "1080p FHD", 720: "720p HD",
                 480: "480p", 360: "360p", 240: "240p"}


def _quality_buttons() -> dict[str, ButtonSpec]:
    return {
        f"q{h}": ButtonSpec(f"q{h}", f"کیفیت {name}", "🎬 {quality} • {size}{warn}",
                            placeholders=("quality", "size", "warn"))
        for h, name in QUALITY_NAMES.items()
    }


_QUALITY_SAMPLE = {f"q{h}": {"quality": name, "size": f"{h // 20}.0 MB", "warn": ""}
                   for h, name in QUALITY_NAMES.items()}

_SPECS = [
    KeyboardSpec(
        "start", "دکمه‌های صفحه شروع", screen="start",
        buttons={
            "help": ButtonSpec("help", "راهنما", "📖 راهنما", style="primary"),
            "add_group": ButtonSpec("add_group", "افزودن به گروه", "➕ افزودن ربات به گروه"),
        },
        layout=(("help",), ("add_group",)),
    ),
    KeyboardSpec(
        "help", "دکمه‌های صفحه راهنما", screen="help",
        buttons={
            "back": ButtonSpec("back", "بازگشت", "🔙 بازگشت"),
            "add_group": ButtonSpec("add_group", "افزودن به گروه", "➕ افزودن ربات به گروه"),
        },
        layout=(("add_group",), ("back",)),
    ),
    KeyboardSpec(
        "join", "دکمه‌های عضویت اجباری", screen="join_required",
        buttons={
            "channels": ButtonSpec("channels", "دکمه کانال‌ها", "📢 عضویت در کانال {n}",
                                   placeholders=("n",)),
            "check": ButtonSpec("check", "عضو شدم", "✅ عضو شدم", style="success"),
        },
        multi=("channels",),
        layout=(("channels",), ("check",)),
        sample={"channels": {"n": "1"}},
    ),
    KeyboardSpec(
        "youtube", "دکمه‌های منوی یوتیوب", screen="yt_menu",
        buttons={
            **_quality_buttons(),
            "audio": ButtonSpec("audio", "فقط صدا (MP3)", "🎵 فقط صدا (MP3) • {size}",
                                style="primary", placeholders=("size",)),
            "thumb": ButtonSpec("thumb", "کاور ویدیو", "🖼 کاور ویدیو"),
            "cancel": ButtonSpec("cancel", "لغو", "❌ لغو", style="danger"),
        },
        layout=(("q2160", "q1440"), ("q1080", "q720"), ("q480", "q360"), ("q240",),
                ("audio",), ("thumb", "cancel")),
        sample={**_QUALITY_SAMPLE, "audio": {"size": "3.2 MB"}},
    ),
    KeyboardSpec(
        "media", "دکمه‌های زیر فایل‌های ارسالی", buttons={}, layout=(),
    ),
]

KEYBOARDS: dict[str, KeyboardSpec] = {spec.key: spec for spec in _SPECS}

# Buttons of custom pages (created by admins) — only a back button is built in.
PAGE_BUTTONS = {"back": ButtonSpec("back", "بازگشت", "🔙 بازگشت")}


for platform in (*GALLERY_PLATFORMS, Platform.YOUTUBE):
    service = platform.value
    gallery_key = "youtube_posts" if platform is Platform.YOUTUBE else service
    KEYBOARDS[gallery_key] = KeyboardSpec(
        gallery_key, f"دکمه‌های پست‌های {PLATFORM_LABELS[platform]}",
        buttons={
            "previous": ButtonSpec("previous", "اسلاید پیشین", "⏮️ قبلی"),
            "next": ButtonSpec("next", "اسلاید بعدی", "بعدی ⏭️"),
            "source": ButtonSpec("source", "لینک پست", "🔗 پست اصلی"),
            "article": ButtonSpec("article", "لینک مقاله", "📄 مشاهدهٔ مقاله", "primary"),
        },
        layout=(("previous", "next"), ("source",), ("article",)),
    )


KEYBOARDS["music"] = KeyboardSpec(
    "music", "منوی موسیقی", screen="music_menu",
    buttons={
        "items": ButtonSpec("items", "آهنگ یا مجموعه", "{name}", placeholders=("name",)),
        "previous": ButtonSpec("previous", "صفحهٔ قبلی", "⏮️ قبلی"),
        "next": ButtonSpec("next", "صفحهٔ بعدی", "بعدی ⏭️"),
        "close": ButtonSpec("close", "بستن", "✖️ بستن", "danger"),
        "back": ButtonSpec("back", "بازگشت", "🔙 بازگشت"),
        "all": ButtonSpec("all", "دانلود همه", "📥 دانلود همه", "success"),
        "zip": ButtonSpec("zip", "ارسال ZIP", "🗜 ZIP", "success"),
        "select": ButtonSpec("select", "انتخاب آهنگ‌ها", "☑️ انتخاب", "primary"),
        "cancel": ButtonSpec("cancel", "لغو انتخاب", "❌ لغو انتخاب"),
        "radio": ButtonSpec("radio", "پخش در رادیو", "▶️ پخش در رادیو"),
        "stop": ButtonSpec("stop", "توقف دریافت", "⏹ توقف", "danger"),
        "continue": ButtonSpec("continue", "ادامهٔ دریافت", "▶️ ادامه ({count})", "success",
                               placeholders=("count",)),
        "send": ButtonSpec("send", "ارسال انتخاب‌ها", "📥 ارسال ({count})", "success",
                           placeholders=("count",)),
    },
    layout=(("items",), ("previous", "next"), ("all", "zip", "select"),
            ("send", "cancel"), ("radio",), ("stop", "continue"), ("back", "close")),
    multi=("items",), sample={"items": {"name": "آهنگ"}, "send": {"count": "۲"}, "continue": {"count": "۲"}},
)


KEYBOARDS["radio"] = KeyboardSpec(
    "radio", "دکمه‌های رادیو", screen="radio_panel",
    buttons={
        key: ButtonSpec(key, label, label)
        for key, label in (
            ("start", "▶️ شروع"), ("skip", "⏭ آهنگ بعدی"), ("pause", "⏸ مکث"),
            ("resume", "▶️ ادامه"), ("stop", "⏹ توقف"), ("refresh", "🔄 تازه‌سازی"),
        )
    },
    layout=(("start", "pause", "resume", "skip"), ("stop", "refresh")),
)


for platform in ADULT_PLATFORMS:
    original = KEYBOARDS["youtube"]
    key = platform.value
    KEYBOARDS[key] = KeyboardSpec(
        key, f"منوی کیفیت {PLATFORM_LABELS[platform]}", screen=f"{key}_yt_menu",
        buttons={name: spec for name, spec in original.buttons.items() if name != "thumb"},
        layout=tuple(tuple(name for name in row if name != "thumb") for row in original.layout),
        sample=original.sample,
    )
