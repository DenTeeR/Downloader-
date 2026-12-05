"""Default text of every screen. Admins can override each one from the bot
(/admin → 🎨 طراحی) with formatting, premium emoji and a sticker."""
from __future__ import annotations

from dataclasses import replace

from ..platforms import ADULT_PLATFORMS, PLATFORM_LABELS, Platform
from .specs import TextSpec

CATEGORIES = {
    "general": "🏠 عمومی",
    "join": "🔒 عضویت اجباری",
    "progress": "⏳ مراحل دانلود",
    "youtube": "▶️ یوتیوب",
    "errors": "❌ خطاها",
    "commands": "⌨️ منوی دستورات",
    "music": "🎵 موسیقی",
}

_SIZE = {"size": "25.3 MB", "limit": "50.0 MB"}

_SPECS = [
    # ---- general ---------------------------------------------------------
    TextSpec(
        "start", "صفحه شروع (/start)", category="general", placeholders=("name", "bot"),
        sample={"name": "علی", "bot": "MyBot"},
        default=(
            "سلام {name} 👋\n\n"
            "به ربات دانلودر خوش اومدی! 🎉\n"
            "کافیه لینک محتوای مورد نظرت رو برام بفرستی تا دانلودش کنم و برات بفرستم.\n\n"
            "📥 <b>پلتفرم‌های پشتیبانی شده:</b>\n"
            "▫️ <b>اینستاگرام</b> — پست، ریلز، کاروسل، استوری\n"
            "▫️ <b>یوتیوب</b> — ویدیو و شورتس با انتخاب کیفیت، یا فقط صدا (MP3)\n"
            "▫️ <b>پینترست، تیک‌تاک و X</b> — عکس و ویدیو\n"
            "▫️ <b>اسپاتیفای</b> — آهنگ، آلبوم و پلی‌لیست (MP3 با کاور)\n"
            "▫️ <b>ساندکلود</b> — آهنگ و پلی‌لیست (MP3)\n\n"
            "🔗 همین الان یه لینک بفرست!"
        ),
    ),
    TextSpec(
        "help", "راهنما (/help)", category="general", placeholders=("max_size", "max_items"),
        sample={"max_size": "50.0 MB", "max_items": "۱۰"},
        default=(
            "📖 <b>راهنمای ربات</b>\n\n"
            "1️⃣ لینک را از برنامه (اینستاگرام، یوتیوب، ...) کپی کنید.\n"
            "2️⃣ لینک را همینجا برای ربات بفرستید.\n"
            "3️⃣ برای یوتیوب کیفیت دلخواه را انتخاب کنید؛ بقیه موارد خودکار دانلود می‌شوند.\n\n"
            "📌 <b>نمونه لینک‌ها:</b>\n"
            "<code>https://www.instagram.com/reel/...</code>\n"
            "<code>https://youtu.be/...</code>\n"
            "<code>https://pin.it/...</code>\n"
            "<code>https://open.spotify.com/track/...</code>\n"
            "<code>https://soundcloud.com/artist/track</code>\n\n"
            "⚠️ حداکثر حجم هر فایل: <b>{max_size}</b>\n"
            "⚠️ برای آلبوم و پلی‌لیست حداکثر <b>{max_items}</b> مورد دانلود می‌شود."
        ),
    ),
    TextSpec("send_link", "پیام بدون لینک", category="general",
             default="🔗 لطفا یک لینک بفرستید. برای راهنما /help را بزنید."),
    TextSpec("unsupported", "لینک پشتیبانی‌نشده", category="general", default=(
        "❌ این لینک پشتیبانی نمی‌شود.\n\n"
        "فقط لینک‌های <b>اینستاگرام، یوتیوب، پینترست، تیک‌تاک، X، اسپاتیفای و ساندکلود</b> را بفرستید."
    )),
    TextSpec("busy", "دانلود قبلی در جریان است", category="general",
             default="⏳ یک دانلود دیگر برای شما در حال انجام است. لطفا تا پایان آن صبر کنید."),
    TextSpec("busy_alert", "دانلود قبلی در جریان است (پیام پاپ‌آپ)", category="general",
             plain=True, default="⏳ یک دانلود دیگر برای شما در حال انجام است."),
    TextSpec("banned", "کاربر مسدود", category="general",
             default="⛔️ دسترسی شما به ربات مسدود شده است."),
    TextSpec("cancelled", "لغو شد", category="general", plain=True, default="❌ لغو شد."),
    TextSpec("media_caption", "کپشن فایل ارسالی (با عنوان)", category="general",
             placeholders=("title", "bot"), sample={"title": "Never Gonna Give You Up", "bot": "MyBot"},
             default="<b>{title}</b>\n\n📥 @{bot}"),
    TextSpec("media_caption_notitle", "کپشن فایل ارسالی (بدون عنوان)", category="general",
             placeholders=("bot",), sample={"bot": "MyBot"}, default="📥 @{bot}"),

    # ---- force join --------------------------------------------------------
    TextSpec("join_required", "درخواست عضویت در کانال", category="join", default=(
        "🔒 برای استفاده از ربات ابتدا در کانال‌های زیر عضو شوید، "
        "سپس روی «✅ عضو شدم» بزنید."
    )),
    TextSpec("join_ok", "عضویت تایید شد", category="join",
             default="✅ عضویت شما تایید شد! حالا لینک مورد نظر را بفرستید."),
    TextSpec("join_not_yet", "هنوز عضو نشده (پاپ‌آپ)", category="join", plain=True,
             default="❌ هنوز در همه کانال‌ها عضو نشده‌اید."),

    # ---- progress ----------------------------------------------------------
    TextSpec("checking", "در حال بررسی لینک", category="progress",
             default="🔎 در حال بررسی لینک..."),
    TextSpec("queued", "در صف دانلود", category="progress",
             default="🕒 در صف دانلود... (سرور شلوغ است)"),
    TextSpec("downloading", "در حال دانلود", category="progress", default="⏳ در حال دانلود..."),
    TextSpec("progress", "نوار پیشرفت (حجم مشخص)", category="progress",
             placeholders=("bar", "percent", "done", "total", "speed"),
             sample={"bar": "▰▰▰▰▰▱▱▱▱▱▱▱", "percent": "42", "done": "10.5 MB",
                     "total": "25.0 MB", "speed": "3.1 MB/s"},
             default="{bar} {percent}%\n📦 {done} / {total}\n🚀 {speed}"),
    TextSpec("progress_unknown", "نوار پیشرفت (حجم نامشخص)", category="progress",
             placeholders=("done", "speed"), sample={"done": "10.5 MB", "speed": "3.1 MB/s"},
             default="📦 {done}\n🚀 {speed}"),
    TextSpec("uploading", "در حال ارسال", category="progress",
             default="📤 در حال ارسال به تلگرام..."),
    TextSpec("from_cache", "ارسال سریع (از کش)", category="progress", default="⚡️ ارسال سریع..."),
    TextSpec("item_label", "شماره آهنگ در پلی‌لیست", category="progress",
             placeholders=("index", "total"), sample={"index": "۲", "total": "۱۰"},
             default="🎵 {index} از {total} — "),
    TextSpec("playlist_header", "شروع پلی‌لیست/آلبوم", category="progress",
             placeholders=("title", "count"), sample={"title": "Global Warming", "count": "۱۰"},
             default="📃 <b>{title}</b>\n🎵 {count} مورد در حال دانلود..."),
    TextSpec("playlist_truncated", "هشدار محدودیت تعداد پلی‌لیست", category="progress",
             placeholders=("total", "count"), sample={"total": "۵۰", "count": "۱۰"},
             default="\n⚠️ از {total} مورد، فقط {count} مورد اول دانلود می‌شود."),
    TextSpec("playlist_done", "پایان پلی‌لیست", category="progress",
             placeholders=("ok", "total"), sample={"ok": "۹", "total": "۱۰"},
             default="✅ دانلود تمام شد: {ok} از {total} مورد ارسال شد."),
    TextSpec("playlist_item_failed", "خطای یک آهنگ از پلی‌لیست", category="progress",
             placeholders=("error", "item"),
             sample={"error": "❌ آهنگ پیدا نشد.", "item": "Artist - Song"},
             default="{error}\n<code>{item}</code>"),

    # ---- youtube -----------------------------------------------------------
    TextSpec("yt_menu", "منوی انتخاب کیفیت", category="youtube",
             placeholders=("title", "channel", "duration"),
             sample={"title": "Me at the zoo", "channel": "jawed", "duration": "0:19"},
             default=("🎬 <b>{title}</b>\n👤 {channel}\n⏱ {duration}\n\n"
                      "👇 کیفیت مورد نظر را انتخاب کنید:")),
    TextSpec("yt_chosen", "شروع دانلود کیفیت انتخابی", category="youtube",
             placeholders=("quality", "title"), sample={"quality": "720p HD", "title": "Me at the zoo"},
             default="⏳ در حال دانلود <b>{quality}</b>...\n🎬 {title}"),
    TextSpec("yt_thumb_caption", "کپشن کاور ویدیو", category="youtube",
             placeholders=("title", "bot"), sample={"title": "Me at the zoo", "bot": "MyBot"},
             default="🖼 کاور: {title}\n\n📥 @{bot}"),
    TextSpec("yt_playlist", "لینک پلی‌لیست یوتیوب", category="youtube",
             default="❌ لینک پلی‌لیست یوتیوب پشتیبانی نمی‌شود. لطفا لینک یک ویدیو را بفرستید."),
    TextSpec("yt_live", "پخش زنده", category="youtube",
             default="❌ دانلود پخش زنده امکان‌پذیر نیست."),
    TextSpec("yt_expired", "منوی منقضی (پاپ‌آپ)", category="youtube", plain=True,
             default="⌛️ این منو منقضی شده. لطفا لینک را دوباره بفرستید."),
    TextSpec("yt_not_yours", "منوی شخص دیگر (پاپ‌آپ)", category="youtube", plain=True,
             default="این منو مال شما نیست."),
    TextSpec("yt_too_big", "کیفیت با حجم زیاد (پاپ‌آپ)", category="youtube", plain=True,
             placeholders=("size", "limit"), sample=_SIZE,
             default="⚠️ حجم این کیفیت حدود {size} است و از حد مجاز ربات ({limit}) بیشتر است. "
                     "کیفیت پایین‌تری انتخاب کنید."),

    # ---- errors ------------------------------------------------------------
    TextSpec("error_generic", "خطای ناشناخته", category="errors",
             default="❌ مشکلی پیش آمد. لطفا بعدا دوباره امتحان کنید."),
    TextSpec("err_download", "خطای کلی دانلود", category="errors",
             default="❌ دانلود با خطا مواجه شد. لطفا بعدا دوباره امتحان کنید."),
    TextSpec("too_large", "حجم بیش از حد", category="errors", placeholders=("size", "limit"),
             sample=_SIZE, default="⚠️ حجم فایل ({size}) بیشتر از حد مجاز ربات ({limit}) است."),
    TextSpec("err_too_large_or_empty", "فایل خیلی بزرگ / دریافت نشد", category="errors",
             default="⚠️ حجم فایل بیشتر از حد مجاز ربات است یا فایلی دریافت نشد."),
    TextSpec("some_skipped", "چند فایل به‌خاطر حجم ارسال نشد", category="errors",
             placeholders=("count", "limit"), sample={"count": "۲", "limit": "50.0 MB"},
             default="⚠️ {count} فایل به‌خاطر حجم زیاد (بیشتر از {limit}) ارسال نشد."),
    TextSpec("err_ig_login", "اینستاگرام: نیاز به ورود", category="errors", default=(
        "🔒 اینستاگرام اجازه دسترسی نداد. این پست خصوصی است یا اتصال ربات به اینستاگرام "
        "نیاز به تمدید دارد. لطفا کمی بعد دوباره امتحان کنید."
    )),
    TextSpec("err_ig_profile", "اینستاگرام: لینک پروفایل", category="errors",
             default="❌ لطفا لینک پست، ریلز یا استوری اینستاگرام را بفرستید (نه لینک پروفایل)."),
    TextSpec("err_yt_login", "یوتیوب: نیاز به ورود", category="errors", default=(
        "🔒 یوتیوب برای این ویدیو ورود به حساب می‌خواهد (محدودیت سنی/خصوصی) "
        "یا اتصال ربات به یوتیوب نیاز به تمدید دارد."
    )),
    TextSpec("err_yt_blocked", "یوتیوب: دسترسی سرور محدود شد", category="errors",
             default="🚫 یوتیوب دسترسی ربات را موقتا محدود کرده است. لطفا کمی بعد امتحان کنید."),
    TextSpec("err_login", "محتوای خصوصی", category="errors",
             default="🔒 این محتوا خصوصی است یا نیاز به ورود به حساب دارد."),
    TextSpec("err_unavailable", "محتوا در دسترس نیست", category="errors",
             default="❌ این محتوا در دسترس نیست یا حذف شده است."),
    TextSpec("err_unsupported_link", "نوع لینک پشتیبانی نمی‌شود", category="errors",
             default="❌ این نوع لینک پشتیبانی نمی‌شود."),
    TextSpec("err_article", "ساخت مقاله", "❌ انتشار مقاله انجام نشد.", "errors"),
    TextSpec("err_no_media", "فایلی پیدا نشد", category="errors",
             default="❌ فایلی برای دانلود در این لینک پیدا نشد."),
    TextSpec("err_drm", "محتوای DRM", category="errors",
             default="❌ این محتوا با DRM محافظت شده و قابل دانلود نیست."),
    TextSpec("err_timeout", "زمان دانلود طولانی", category="errors",
             default="⏱ زمان دانلود بیش از حد طول کشید."),
    TextSpec("err_spotify_link", "اسپاتیفای: لینک نامعتبر", category="errors",
             default="❌ فقط لینک آهنگ، آلبوم یا پلی‌لیست اسپاتیفای پشتیبانی می‌شود."),
    TextSpec("err_spotify_fetch", "اسپاتیفای: اطلاعات دریافت نشد", category="errors",
             default="❌ اطلاعات این لینک از اسپاتیفای دریافت نشد."),
    TextSpec("err_playlist_empty", "پلی‌لیست خالی", category="errors",
             default="❌ آهنگی در این لینک پیدا نشد."),
    TextSpec("err_song_not_found", "آهنگ پیدا نشد", category="errors", placeholders=("title",),
             sample={"title": "Song"}, default="❌ آهنگ «{title}» پیدا نشد."),

    # ---- bot command menu ----------------------------------------------------
    TextSpec("cmd_start", "توضیح دستور /start در منو", category="commands", plain=True,
             default="شروع"),
    TextSpec("cmd_help", "توضیح دستور /help در منو", category="commands", plain=True,
             default="راهنما"),
]

TEXTS: dict[str, TextSpec] = {spec.key: spec for spec in _SPECS}


GALLERY_PLATFORMS = (Platform.INSTAGRAM, Platform.PINTEREST, Platform.TIKTOK, Platform.TWITTER)
for platform in (*GALLERY_PLATFORMS, Platform.SPOTIFY, Platform.SOUNDCLOUD, Platform.YOUTUBE):
    service = platform.value
    CATEGORIES.setdefault(service, PLATFORM_LABELS[platform])
    for key in ("checking", "queued", "downloading", "uploading", "from_cache", "err_download",
                "err_login", "err_no_media", "err_unavailable", "err_unsupported_link",
                "media_caption", "media_caption_notitle"):
        name = f"{service}_{key}"
        TEXTS[name] = replace(TEXTS[key], key=name, category=service)

for platform in (*GALLERY_PLATFORMS, Platform.YOUTUBE):
    service = platform.value
    for base, title, default, samples in (
        ("description", "کپشن توضیحات پست", "<b>{title}</b>\n{description}", {
            "title": "عنوان", "description": "متن پست", "bot": "MyBot"}),
        ("published", "آماده شدن مقاله", "📄 مقالهٔ پست آماده است.", {}),
        ("publishing", "ساخت مقاله", "📄 در حال ساخت مقالهٔ پست…", {}),
        ("page_expired", "اسلاید منقضی شده", "این نمایش منقضی شده. لینک را دوباره بفرستید.", {}),
    ):
        key = f"{service}_{base}"
        TEXTS[key] = TextSpec(key, title, default, service, tuple(samples), sample=samples,
                              plain=base == "page_expired")


for key, title, default in (
    ("music_usage", "راهنمای جست‌وجوی آهنگ", "🔎 نام آهنگ را بنویسید. نمونه <code>/music خواننده - آهنگ</code>"),
    ("spotify_usage", "راهنمای جست‌وجوی هنرمند", "🔎 نام هنرمند را بنویسید. نمونه <code>/spotify نام هنرمند</code>"),
    ("music_search", "جست‌وجوی موسیقی", "🔎 در حال جست‌وجوی موسیقی…"),
    ("music_empty", "جست‌وجوی بی‌نتیجه", "آهنگی پیدا نشد. املای دیگری را امتحان کنید."),
    ("cmd_music", "توضیح دستور /music", "جست‌وجوی آهنگ"),
    ("cmd_spotify", "توضیح دستور /spotify", "جست‌وجوی هنرمند"),
):
    TEXTS[key] = TextSpec(key, title, default, "music", plain=key.startswith("cmd_"))
TEXTS["music_menu"] = TextSpec("music_menu", "فهرست آهنگ‌ها",
                              "🎵 <b>{title}</b>\nصفحهٔ {page} از {pages}",
                              "music", ("title", "page", "pages"),
                              sample={"title": "آلبوم", "page": "۱", "pages": "۳"})

TEXTS["youtube_post_text"] = TextSpec("youtube_post_text", "پست متنی یوتیوب",
                                    "{text}", "youtube", ("text",), sample={"text": "متن پست"})
TEXTS["youtube_posts_disabled"] = TextSpec("youtube_posts_disabled", "پست یوتیوب خاموش است",
                                         "دریافت پست‌های یوتیوب خاموش است.", "youtube")

TEXTS["group_help"] = TextSpec("group_help", "راهنمای گروه",
                              "🔗 لینک را در گروه بفرستید. اگر ربات پیام‌های عادی را دریافت نمی‌کند، "
                              "به پیام ربات پاسخ دهید یا <code>/download@{bot} LINK</code> را بفرستید.",
                              "general", ("bot",), sample={"bot": "DownloaderBot"})
TEXTS["insta_usage"] = TextSpec("insta_usage", "راهنمای استوری",
                               "نام کاربری اینستاگرام را بنویسید. نمونه <code>/insta USERNAME</code>",
                               "instagram")
TEXTS["cmd_insta"] = TextSpec("cmd_insta", "توضیح دستور /insta", "استوری اینستاگرام",
                             "commands", plain=True)


CATEGORIES["checkers"] = "👁 چکرها"
for key, title, default in (
    ("check_help", "راهنمای چکر", "👁 <b>چکرها</b>\n<code>/insta_checker USERNAME</code>\n"
                                "<code>/youtube_checker @CHANNEL videos</code>\n"
                                "اینستاگرام <code>posts</code>، <code>stories</code> یا <code>all</code>\n"
                                "یوتیوب <code>videos</code>، <code>shorts</code>، <code>posts</code> یا <code>all</code>"),
    ("check_details", "جزئیات چکر", "👁 <b>{name}</b> · {kind}"),
    ("err_disk_space", "فضای خالی کم است", "فضای خالی سرور برای این دریافت کافی نیست. کمی بعد دوباره تلاش کنید."),
    ("queue_full", "صف پر است", "صف دانلود پر است. کمی بعد دوباره تلاش کنید."),
    ("queue_interrupted", "کار قطع‌شده", "بات دوباره راه‌اندازی شد. برای بررسی نتیجه، به پیام‌های همین گفت‌وگو نگاه کنید. برای درخواست تازه لینک را دوباره بفرستید."),
    ("check_disabled", "چکر خاموش است", "چکرها خاموش‌اند."),
    ("check_limit", "سقف چکرها", "به سقف حساب‌های ثبت‌شده رسیده‌اید."),
    ("check_added", "ثبت حساب", "✅ حساب <b>{name}</b> ثبت شد. اولین بررسی فقط موارد موجود را ثبت می‌کند."),
    ("check_new", "محتوای تازه", "🆕 <b>{name}</b> محتوای تازه منتشر کرد.\n{url}"),
):
    placeholders = tuple(name for name in ("name", "url", "kind") if "{" + name + "}" in default)
    TEXTS[key] = TextSpec(key, title, default, "checkers", placeholders,
                          sample={key: value for key, value in {"name": "account", "url": "https://www.youtube.com/", "kind": "پست"}.items()
                                  if key in placeholders})


CATEGORIES["radio"] = "📻 رادیو"
for key, title, default in (
    ("radio_setup", "رادیو تنظیم نشده", "برای این گفت‌وگو هنوز نشانی RTMP تنظیم نشده است."),
    ("radio_usage", "افزودن آهنگ", "برای افزودن به صف، <code>/radio_add LINK</code> را بفرستید."),
    ("radio_full", "صف رادیو پر است", "صف رادیو ظرفیت بیشتری ندارد."),
    ("radio_error", "خطای پخش رادیو", "ارتباط پخش برقرار نشد یا قطع شد."),
):
    TEXTS[key] = TextSpec(key, title, default, "radio")
for key, label in (
    ("radio_play", "▶️ پخش در رادیو"), ("radio_btn_mode", "حالت پخش"), ("radio_btn_previous", "⏮ قبلی"), ("radio_btn_clear", "خالی‌کردن صف"),
):
    TEXTS[key] = TextSpec(key, label, label, "radio", plain=True)
for key, label, text in (
    ("radio_open", "بازکردن رادیو", "📻 رادیو"),
    ("radio_setup_usage", "راهنمای راه‌اندازی", "<code>/radio_setup -1001234567890</code> را با شناسهٔ گروه یا کانال بفرستید."),
    ("radio_setup_unseen", "پخش مشاهده نشده", "ابتدا پخش زندهٔ مقصد را در تلگرام شروع کنید تا ربات آن را شناسایی کند."),
    ("radio_setup_prompt", "دریافت کلید استریم", "آدرس RTMPS و کلید استریم را با یک فاصله در همین پی‌وی بفرستید. لغو با /radio_cancel."),
    ("radio_setup_delete", "حذف پیام کلید", "پیام کلید پاک نشد. آن را حذف کنید و دوباره بفرستید."),
    ("radio_setup_invalid", "نشانی استریم نامعتبر", "آدرس یا کلید معتبر نیست، یا ظرفیت ایستگاه‌ها پر است."),
):
    TEXTS[key] = TextSpec(key, label, text, "radio")
TEXTS["radio_setup_done"] = TextSpec("radio_setup_done", "ثبت استریم",
                                    "✅ مقصد ثبت شد. <code>/radio {chat}</code>", "radio", ("chat",),
                                    sample={"chat": "-1001234567890"})
TEXTS["radio_mode"] = TextSpec("radio_mode", "حالت فعلی رادیو", "حالت · {mode}", "radio", ("mode",),
                               sample={"mode": "عادی"})
TEXTS["radio_panel"] = TextSpec(
    "radio_panel", "پنل رادیو", "📻 <b>رادیو</b>\n🎵 {current}\n⏱ {elapsed} · در صف {count}",
    "radio", ("current", "elapsed", "count"),
    sample={"current": "آهنگ", "elapsed": "1:20", "count": "۲"},
)

TEXTS["music_share"] = TextSpec("music_share", "دکمهٔ اشتراک‌گذاری", "📤 اشتراک‌گذاری", "music", plain=True)
TEXTS["music_audio_caption"] = TextSpec(
    "music_audio_caption", "کپشن آهنگ", "🎧 <b>{artist} — {title}</b>\n\n<blockquote>⏱ {duration}</blockquote>",
    "music", ("artist", "title", "duration"), sample={"artist": "خواننده", "title": "آهنگ", "duration": "4:27"},
)
TEXTS["err_groups_disabled"] = TextSpec("err_groups_disabled", "دانلود گروه خاموش شد",
                                       "دانلود در گروه‌ها خاموش است.", "general")


for platform in ADULT_PLATFORMS:
    CATEGORIES[platform.value] = "🔞 " + PLATFORM_LABELS[platform]
    for base in ("yt_menu", "yt_chosen", "media_caption", "media_caption_notitle", "checking",
                 "downloading", "uploading", "err_login", "err_no_media", "err_download"):
        key = f"{platform.value}_{base}"
        TEXTS[key] = replace(TEXTS[base], key=key, category=platform.value)

TEXTS["adult_delete_notice"] = TextSpec(
    "adult_delete_notice", "اعلان حذف فایل ۱۸+", "<blockquote>این فایل بعد از {time} ثانیه حذف می‌شود.</blockquote>",
    "general", ("time",), sample={"time": "۱۰"},
)
TEXTS["adult_search_results"] = TextSpec("adult_search_results", "نتایج جست‌وجو",
                                       "نتایج جست‌وجو · صفحهٔ {page} از {total}", "general",
                                       ("page", "total"), sample={"page": "۱", "total": "۴"})
TEXTS["adult_handoff_unavailable"] = TextSpec("adult_handoff_unavailable", "خطای ربات دوم",
                                            "ربات دوم در دسترس نیست. از مدیر بخواهید تنظیم آن را بررسی کند.", "general")
TEXTS["adult_delete_failed"] = TextSpec("adult_delete_failed", "حذف لینک ۱۸+ ناموفق",
                                       "برای ادامه باید ربات اجازهٔ حذف لینک را داشته باشد.", "general")

TEXTS["radio_private_usage"] = TextSpec(
    "radio_private_usage", "مدیریت رادیو در پی‌وی",
    "شناسهٔ مقصد را هم وارد کنید.\n<code>/radio -1001234567890</code>\n"
    "<code>/radio_add -1001234567890 LINK</code>", "radio",
)

TEXTS["cmd_checker"] = TextSpec("cmd_checker", "توضیح دستور /checker", "چکر حساب‌ها", "commands", plain=True)
TEXTS["cmd_download"] = TextSpec("cmd_download", "توضیح دستور /download", "دانلود لینک", "commands", plain=True)

TEXTS["music_stopped"] = TextSpec("music_stopped", "توقف دریافت دسته‌ای",
                                 "⏹ دریافت متوقف شد. می‌توانید از منوی موسیقی ادامه دهید.", "music")
