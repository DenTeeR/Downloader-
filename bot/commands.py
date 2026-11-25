from aiogram import Bot
from aiogram.types import BotCommand, BotCommandScopeChat

from .ui import Design


PRIVATE_ADMIN_COMMANDS = {
    "admin": "پنل مدیریت",
    "health": "وضعیت ربات",
    "addadmin": "افزودن مدیر",
    "deladmin": "حذف مدیر اضافه‌شده",
    "backup_every": "زمان‌بندی بکاپ",
    "ban": "مسدود کردن کاربر",
    "unban": "رفع مسدودی کاربر",
    "update": "به‌روزرسانی از میزبان",
}


async def set_commands(bot: Bot, design: Design, admin_chat: int | None = None) -> None:
    """Register designable commands and the optional private administrator menu."""
    commands = [
        BotCommand(command=key, description=design.text(f"cmd_{key}")[:256] or key)
        for key in ("start", "help", "insta", "music", "spotify", "checker", "download")
    ]
    if admin_chat is None:
        await bot.set_my_commands(commands)
        return
    commands.extend(BotCommand(command=command, description=description)
                    for command, description in PRIVATE_ADMIN_COMMANDS.items())
    await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=admin_chat))
