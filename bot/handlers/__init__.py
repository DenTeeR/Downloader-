from aiogram import Router

from . import admin, adult, backups, checkers, cookie_health, cookies, design, download, features, gallery, membership, music, operations, radio, shares, start, updates


def setup_routers() -> Router:
    root = Router(name="root")
    # Order matters: the download router catches every remaining text message,
    # so admin conversations (design studio, cookies, broadcast) must come first.
    root.include_routers(start.router, admin.router, admin.reply_admin, design.router, cookies.router, cookie_health.router, features.router, adult.router, backups.router,
                         gallery.router, music.router, checkers.router, membership.router, operations.router, operations.events, radio.router, shares.router, updates.router, download.router)
    return root
