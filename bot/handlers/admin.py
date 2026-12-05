"""Admin panel: statistics, broadcast, ban/unban. Only for ADMIN_IDS.
The design studio and the cookie manager live in design.py / cookies.py."""
from __future__ import annotations

import asyncio
import re
import logging

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BotCommandScopeChat, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..commands import set_commands
from ..config import Config
from ..database import Database
from ..platforms import PLATFORM_LABELS, Platform
from ..ui import Design
from ..utils import fa

log = logging.getLogger(__name__)
router = Router(name="admin")


class AdminOnly(BaseMiddleware):
    """Silently ignore admin routes for everyone else."""

    async def __call__(self, handler, event, data):  # type: ignore[override]
        user = data.get("event_from_user")
        config: Config = data["config"]
        chat = data.get("event_chat")
        db: Database = data["db"]
        if user is None or chat is None or chat.type != ChatType.PRIVATE or not await db.is_admin(user.id, config):
            return None
        return await handler(event, data)


def admin_router(name: str) -> Router:
    r = Router(name=name)
    r.message.middleware(AdminOnly())
    r.callback_query.middleware(AdminOnly())
    return r


router = admin_router("admin")
reply_admin = Router(name="reply-admin")


class Broadcast(StatesGroup):
    waiting_message = State()


def button(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, style=style)


def panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [button("📊 آمار", "admin|stats"), button("📢 ارسال همگانی", "admin|broadcast")],
        [button("🎨 طراحی ربات (متن، استیکر، دکمه)", "ds|home", "primary")],
        [button("⚙️ قابلیت‌ها", "ft|home"), button("🩺 وضعیت", "health|overview")],
        [button("💾 بکاپ دیتابیس", "backup|home"), button("👥 مدیران", "admins|home")],
        [button("🍪 کوکی‌های سرویس‌ها", "ck|home", "success")],
    ])


PANEL_TEXT = "👨‍💻 <b>پنل مدیریت</b>\nیکی از گزینه‌ها را انتخاب کنید:"
STATS_TEXT = (
    "📊 <b>آمار ربات</b>\n\n"
    "👥 کل کاربران: <b>{users}</b>\n"
    "🆕 کاربران جدید امروز: <b>{users_today}</b>\n"
    "🔥 کاربران فعال امروز: <b>{active_today}</b>\n"
    "⛔️ مسدود شده: <b>{banned}</b>\n\n"
    "📥 کل دانلودها: <b>{downloads}</b>\n"
    "📅 دانلودهای امروز: <b>{downloads_today}</b>\n"
    "❌ دانلودهای ناموفق: <b>{failed}</b>\n"
    "{per_platform}"
)


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext, bot: Bot, design: Design) -> None:
    await state.clear()
    await message.answer(PANEL_TEXT, reply_markup=panel_keyboard())
    try:
        await set_commands(bot, design, message.chat.id)
    except TelegramAPIError:
        log.info("Could not register the private administrator command menu")


@router.callback_query(F.data == "admin|home")
async def back_home(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(PANEL_TEXT, reply_markup=panel_keyboard())
        except TelegramAPIError:
            await callback.message.answer(PANEL_TEXT, reply_markup=panel_keyboard())


@router.callback_query(F.data == "admin|stats")
async def show_stats(callback: CallbackQuery, db: Database) -> None:
    stats = await db.stats()
    lines = []
    for platform, count in stats.pop("per_platform"):
        try:
            name = PLATFORM_LABELS[Platform(platform)]
        except ValueError:
            name = platform
        lines.append(f"▫️ {name}: <b>{fa(count)}</b>")
    per_platform = ("\n📈 <b>به تفکیک پلتفرم:</b>\n" + "\n".join(lines)) if lines else ""
    text = STATS_TEXT.format(**{k: fa(v) for k, v in stats.items()}, per_platform=per_platform)
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_text(text, reply_markup=panel_keyboard())


@router.callback_query(F.data == "admin|broadcast")
async def ask_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Broadcast.waiting_message)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "📢 پیام مورد نظر برای ارسال همگانی را بفرستید (متن، عکس، ویدیو و ...).\n"
            "برای لغو /cancel را بزنید.")


@router.message(Command("cancel"), StateFilter("*"))
async def cancel(message: Message, state: FSMContext) -> None:
    if await state.get_state() is not None:
        await state.clear()
        await message.answer("❌ لغو شد.", reply_markup=panel_keyboard())


@router.message(Broadcast.waiting_message)
async def do_broadcast(message: Message, bot: Bot, db: Database, state: FSMContext) -> None:
    await state.clear()
    user_ids = await db.all_user_ids()
    status = await message.answer(f"📤 ارسال به {fa(len(user_ids))} کاربر شروع شد...")
    # Run in the background so the bot keeps answering other users meanwhile.
    asyncio.create_task(_broadcast(bot, message, user_ids, status))


async def _broadcast(bot: Bot, source: Message, user_ids: list[int], status: Message) -> None:
    ok = blocked = failed = 0
    for user_id in user_ids:
        for _ in range(2):
            try:
                await bot.copy_message(user_id, source.chat.id, source.message_id)
                ok += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
                continue
            except TelegramForbiddenError:
                blocked += 1
            except TelegramAPIError:
                failed += 1
            break
        await asyncio.sleep(0.05)  # stay under ~20 messages/second
    try:
        await status.edit_text(
            "✅ ارسال همگانی تمام شد.\n\n"
            f"✔️ موفق: <b>{fa(ok)}</b>\n"
            f"🚫 ربات را بلاک کرده‌اند: <b>{fa(blocked)}</b>\n"
            f"❌ خطا: <b>{fa(failed)}</b>")
    except TelegramAPIError:
        log.exception("Could not report broadcast result")


@router.message(Command("ban", "unban"))
async def ban_user(message: Message, command: CommandObject, db: Database) -> None:
    arg = (command.args or "").strip()
    if not arg.lstrip("-").isdigit():
        await message.answer("استفاده: <code>/ban 123456789</code> یا <code>/unban 123456789</code>")
        return
    user_id = int(arg)
    banned = command.command == "ban"
    if not await db.set_banned(user_id, banned):
        await message.answer("❌ کاربری با این شناسه پیدا نشد.")
        return
    await message.answer(f"✅ کاربر <code>{user_id}</code> {'مسدود' if banned else 'آزاد'} شد.")


@router.message(Command("addadmin", "deladmin"))
async def manage_administrator(message: Message, command: CommandObject, bot: Bot,
                               config: Config, db: Database) -> None:
    username = (command.args or "").strip().removeprefix("@")
    if not re.fullmatch(r"[a-zA-Z0-9_]{3,32}", username):
        await message.answer(f"نمونه <code>/{command.command} @username</code>")
        return
    owner = message.from_user.id
    allowed = await db.admin_ids(config)
    for user_id in await db.private_users_for(username):
        try:
            chat = await bot.get_chat(user_id)
        except TelegramAPIError:
            continue
        if chat.type != ChatType.PRIVATE or (chat.username or "").casefold() != username.casefold():
            continue
        if command.command == "deladmin":
            if owner not in config.admin_ids:
                await message.answer("حذف مدیر در اختیار مدیر اصلی ربات است.")
                return
            if user_id in config.admin_ids:
                await message.answer("شناسهٔ مدیر اصلی در تنظیمات سرور ثبت شده است.")
                return
            await db.revoke_admin_tree(user_id)
            try:
                await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=user_id))
            except TelegramAPIError:
                pass
            await message.answer("دسترسی مدیر حذف شد.")
        elif user_id in allowed:
            await message.answer("این حساب همین حالا مدیر است.")
        else:
            await db.grant_admin(user_id, owner)
            await message.answer("دسترسی مدیر ثبت شد.")
        return
    await message.answer("از این کاربر بخواهید در پی‌وی ربات /start را بزند.")


@router.callback_query(F.data == "admins|home")
async def admins_panel(callback: CallbackQuery, config: Config, db: Database) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        allowed = await db.admin_ids(config)
        ids = "\n".join(f"<code>{user_id}</code>" for user_id in sorted(allowed))
        await callback.message.edit_text("👥 <b>مدیران ربات</b>\n" + ids +
                                         "\n\n<code>/addadmin @username</code>\n"
                                         "<code>/deladmin @username</code>",
                                         reply_markup=panel_keyboard())


@reply_admin.message(Command("add_admin", "delete_admin", "list_admin"))
async def reply_administrator(message: Message, command: CommandObject, bot: Bot,
                              config: Config, db: Database) -> None:
    owner = message.from_user
    if not owner or owner.id not in config.admin_ids:
        return
    if message.chat.type != ChatType.PRIVATE and await db.get_setting("feature:groups") == "off":
        return
    admins = await db.admin_ids(config)
    if command.command == "list_admin":
        argument = (command.args or "1").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,5}", argument):
            await message.reply("شمارهٔ صفحه را بعد از <code>/list_admin</code> بنویسید.")
            return
        start = (int(argument) - 1) * 10
        rows = [f'<a href="tg://user?id={user}">{user}</a> · {"اصلی" if user in config.admin_ids else "افزوده‌شده"}'
                for user in sorted(admins)[start:start + 10]]
        await message.reply("\n".join(rows) if rows else "در این صفحه مدیری وجود ندارد.")
        return
    reply = message.reply_to_message
    target = reply.from_user if reply else None
    if not target or target.is_bot or reply.sender_chat:
        await message.reply("این دستور را در پاسخ به پیام خود کاربر بفرستید.")
        return
    if command.command == "add_admin":
        if target.id in admins:
            await message.reply("این حساب همین حالا مدیر است.")
        else:
            await db.grant_admin(target.id, owner.id)
            await message.reply("دسترسی مدیر ثبت شد.")
        return
    if target.id in config.admin_ids:
        await message.reply("شناسهٔ مدیر اصلی در تنظیمات سرور ثبت شده است.")
        return
    if target.id not in admins:
        await message.reply("این حساب مدیر فعال نیست.")
        return
    removed = await db.revoke_admin_tree(target.id)
    if removed:
        try:
            await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=target.id))
        except TelegramAPIError:
            pass
    await message.reply(f"دسترسی {fa(removed)} حساب حذف شد.")
