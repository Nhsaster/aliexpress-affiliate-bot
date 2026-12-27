from __future__ import annotations

import asyncio
import logging

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import BotCommand

from ae_bot.aliexpress.client import AliExpressClient
from ae_bot.bot.handlers import register_routers
from ae_bot.config import Settings, get_settings
from ae_bot.logging_utils import setup_logging
from ae_bot.services.deal_service import DealService
from ae_bot.services.enrichment import CompositeEnricher
from ae_bot.services.link_extractor import LinkExtractor
from ae_bot.storage.database import Database

logger = logging.getLogger(__name__)


async def configure_bot_commands(bot: Bot) -> None:
    """Register the public Telegram command menu for users."""
    commands = [
        BotCommand(command="start", description="Start & choose language (AR / Darija / FR)"),
        BotCommand(command="help", description="Usage guide & Coins Hub tips for Algeria"),
        BotCommand(command="lang", description="Switch language (AR / الدارجة / FR)"),
        BotCommand(command="hot", description="Trending AliExpress deals (optional keywords)"),
        BotCommand(command="myid", description="Show your Telegram user & chat ID"),
    ]
    await bot.set_my_commands(commands)


def create_dispatcher(
    *,
    settings: Settings,
    db: Database,
    link_extractor: LinkExtractor,
    deal_service: DealService,
    enricher: CompositeEnricher,
) -> Dispatcher:
    """Construct and wire the aiogram Dispatcher with shared services and routers."""
    dp = Dispatcher(
        settings=settings,
        db=db,
        link_extractor=link_extractor,
        deal_service=deal_service,
        enricher=enricher,
    )
    register_routers(dp)
    return dp


async def run_bot() -> None:
    """Initialize all services, register Telegram commands, and run long polling."""
    settings = get_settings()
    setup_logging(settings)

    api_http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        verify=True,
        headers={"Accept": "application/json"},
    )
    extractor_http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        verify=True,
    )
    enricher_http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        verify=True,
    )
    db = Database(settings.db_path)
    api_client = AliExpressClient(settings=settings, http_client=api_http_client)
    link_extractor = LinkExtractor(db=db, http_client=extractor_http_client)
    enricher = CompositeEnricher(settings=settings, db=db, http_client=enricher_http_client)
    deal_service = DealService(
        settings=settings,
        api_client=api_client,
        db=db,
        enricher=enricher,
    )
    bot = Bot(
        token=settings.telegram_bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = create_dispatcher(
        settings=settings,
        db=db,
        link_extractor=link_extractor,
        deal_service=deal_service,
        enricher=enricher,
    )

    try:
        await db.init()
        try:
            await configure_bot_commands(bot)
        except Exception as exc:
            logger.warning("Failed to set Telegram bot command menu: %s", exc)

        logger.info(
            "Starting AliExpress Affiliate Bot (country=%s, currency=%s, default_lang=%s)",
            settings.default_country,
            settings.default_currency,
            settings.default_language,
        )
        retry_delay = 3.0
        while True:
            try:
                await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
                break
            except TelegramNetworkError as exc:
                logger.warning(
                    "Telegram network error (%s); retrying polling in %.0fs...",
                    exc,
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 1.5, 15.0)
    finally:
        logger.info("Shutting down bot services...")
        for name, closer in (
            ("bot.session", bot.session.close),
            ("api_client", api_client.aclose),
            ("link_extractor", link_extractor.aclose),
            ("enricher", enricher.aclose),
            ("api_http_client", api_http_client.aclose),
            ("extractor_http_client", extractor_http_client.aclose),
            ("enricher_http_client", enricher_http_client.aclose),
            ("db", db.close),
        ):
            try:
                await closer()
            except Exception as exc:
                logger.warning("Error closing %s: %s", name, exc)


if __name__ == "__main__":
    asyncio.run(run_bot())
