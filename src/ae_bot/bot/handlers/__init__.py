from __future__ import annotations

from aiogram import Dispatcher

from ae_bot.bot.handlers.callbacks import router as callbacks_router
from ae_bot.bot.handlers.commands import router as commands_router
from ae_bot.bot.handlers.links import router as links_router


def register_routers(dp: Dispatcher) -> None:
    """Register all bot routers in priority order (commands -> callbacks -> links)."""
    dp.include_router(commands_router)
    dp.include_router(callbacks_router)
    dp.include_router(links_router)


__all__ = [
    "callbacks_router",
    "commands_router",
    "links_router",
    "register_routers",
]
