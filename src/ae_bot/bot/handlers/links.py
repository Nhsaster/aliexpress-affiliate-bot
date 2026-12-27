from __future__ import annotations

import logging
import math
import time

from aiogram import F, Router
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message

from ae_bot.bot.emojis import is_custom_emoji_bad_request, replace_leading_emoji
from ae_bot.bot.formatter import build_deal_keyboard, format_photo_caption
from ae_bot.bot.i18n import normalize_lang, t
from ae_bot.config import Settings
from ae_bot.services.deal_service import DealService
from ae_bot.services.link_extractor import (
    LinkExtractor,
    extract_title_hint_from_message_text,
)
from ae_bot.storage.database import Database

logger = logging.getLogger(__name__)

router = Router(name="links")


class CooldownTracker:
    """Lightweight monotonic per-user cooldown tracker with bounded memory."""

    def __init__(self, max_entries: int = 5000) -> None:
        self._last_seen: dict[int, float] = {}
        self._max_entries = max_entries

    def remaining(self, user_id: int, cooldown_seconds: float, now: float | None = None) -> float:
        if cooldown_seconds <= 0:
            return 0.0
        current = time.monotonic() if now is None else now
        last = self._last_seen.get(user_id)
        if last is None:
            return 0.0
        elapsed = current - last
        return max(0.0, cooldown_seconds - elapsed)

    def mark(self, user_id: int, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        if len(self._last_seen) >= self._max_entries:
            cutoff = current - 3600.0
            self._last_seen = {
                uid: ts for uid, ts in self._last_seen.items() if ts >= cutoff
            }
            if len(self._last_seen) >= self._max_entries:
                self._last_seen.clear()
        self._last_seen[user_id] = current

    def clear(self) -> None:
        self._last_seen.clear()


cooldown_tracker = CooldownTracker()


def _chat_type_str(message: Message) -> str:
    raw = getattr(message.chat, "type", "private")
    return str(raw.value if hasattr(raw, "value") else raw).lower()


@router.message(F.text | F.caption)
async def handle_links_message(
    message: Message,
    settings: Settings,
    db: Database,
    link_extractor: LinkExtractor,
    deal_service: DealService,
) -> None:
    text = message.text if message.text is not None else (message.caption or "")
    entities = message.entities if message.text is not None else message.caption_entities

    chat_type = _chat_type_str(message)
    is_private = chat_type == "private"

    candidates = link_extractor.find_candidates(text, entities, allow_bare_id=is_private)
    if not candidates:
        return

    user_id = message.from_user.id if message.from_user else 0
    lang = normalize_lang(
        await db.get_user_language(user_id, settings.default_language)
        if user_id
        else settings.default_language,
        settings.default_language,
    )

    if user_id and settings.user_cooldown_seconds > 0:
        remaining = cooldown_tracker.remaining(user_id, settings.user_cooldown_seconds)
        if remaining > 0:
            if is_private:
                await message.reply(
                    t(lang, "cooldown_active", seconds=max(1, math.ceil(remaining))),
                    parse_mode=ParseMode.HTML,
                )
            return
        cooldown_tracker.mark(user_id)

    if message.bot is not None:
        try:
            await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        except Exception:
            logger.debug("Unable to send typing action")

    use_custom = settings.enable_custom_emojis
    status_msg: Message | None = None
    try:
        searching_text = replace_leading_emoji(
            t(lang, "searching"),
            "searching",
            enabled=use_custom,
        )
        try:
            status_msg = await message.reply(searching_text, parse_mode=ParseMode.HTML)
        except TelegramBadRequest as exc:
            if use_custom and is_custom_emoji_bad_request(exc):
                status_msg = await message.reply(t(lang, "searching"), parse_mode=ParseMode.HTML)
            else:
                raise
    except Exception:
        logger.debug("Unable to send status message")

    try:
        resolve_products = getattr(link_extractor, "resolve_products", None)
        resolved_items = None
        if callable(resolve_products):
            candidate_items = await resolve_products(
                text,
                entities,
                allow_bare_id=is_private,
                max_items=settings.max_links_per_message,
            )
            if isinstance(candidate_items, list):
                resolved_items = candidate_items

        if resolved_items is None:
            product_ids = await link_extractor.resolve_product_ids(
                text,
                entities,
                allow_bare_id=is_private,
                max_items=settings.max_links_per_message,
            )
            resolved_tuples: list[tuple[str, float | None, float | None]] = [
                (pid, None, None) for pid in product_ids
            ]
        else:
            resolved_tuples = [
                (item.product_id, item.sale_price_usd, item.original_price_usd)
                for item in resolved_items
            ]

        if not resolved_tuples:
            await db.log_request("unresolved", chat_type, "not_found")
            if is_private:
                await message.reply(t(lang, "product_not_found"), parse_mode=ParseMode.HTML)
            return

        shared_msg_text = (
            text
            if len(resolved_tuples) == 1 and extract_title_hint_from_message_text(text) is not None
            else None
        )

        for product_id, hint_sale, hint_orig in resolved_tuples:
            try:
                extra_kwargs: dict[str, object] = {}
                if hint_sale is not None or hint_orig is not None:
                    extra_kwargs["hint_sale_price_usd"] = hint_sale
                    extra_kwargs["hint_original_price_usd"] = hint_orig
                if shared_msg_text is not None:
                    extra_kwargs["message_text"] = shared_msg_text

                if extra_kwargs:
                    try:
                        bundle = await deal_service.build_deal(
                            product_id,
                            lang=lang,
                            force_refresh=False,
                            **extra_kwargs,  # type: ignore[arg-type]
                        )
                    except TypeError:
                        extra_kwargs.pop("message_text", None)
                        if extra_kwargs:
                            bundle = await deal_service.build_deal(
                                product_id,
                                lang=lang,
                                force_refresh=False,
                                **extra_kwargs,  # type: ignore[arg-type]
                            )
                        else:
                            bundle = await deal_service.build_deal(
                                product_id,
                                lang=lang,
                                force_refresh=False,
                            )
                else:
                    bundle = await deal_service.build_deal(
                        product_id,
                        lang=lang,
                        force_refresh=False,
                    )
            except Exception:
                logger.exception("Error building deal for product_id=%s", product_id)
                await db.log_request(product_id, chat_type, "error")
                await message.reply(t(lang, "generic_error"), parse_mode=ParseMode.HTML)
                continue

            if bundle is None:
                await db.log_request(product_id, chat_type, "not_found")
                await message.reply(t(lang, "product_not_found"), parse_mode=ParseMode.HTML)
                continue

            caption = format_photo_caption(bundle, lang=lang, use_custom_emoji=use_custom)
            keyboard = build_deal_keyboard(bundle, lang=lang, use_custom_emoji=use_custom)
            image_url = bundle.product.product_main_image_url

            sent_photo = False
            if image_url:
                try:
                    await message.reply_photo(
                        photo=image_url,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=keyboard,
                    )
                    sent_photo = True
                except TelegramBadRequest as exc:
                    if use_custom and is_custom_emoji_bad_request(exc):
                        logger.info(
                            "Custom emoji rejected by Telegram for product_id=%s; retrying plain",
                            product_id,
                        )
                        caption = format_photo_caption(bundle, lang=lang, use_custom_emoji=False)
                        keyboard = build_deal_keyboard(bundle, lang=lang, use_custom_emoji=False)
                        try:
                            await message.reply_photo(
                                photo=image_url,
                                caption=caption,
                                parse_mode=ParseMode.HTML,
                                reply_markup=keyboard,
                            )
                            sent_photo = True
                        except Exception as retry_exc:
                            logger.warning(
                                "Plain reply_photo retry failed for product_id=%s (%s)",
                                product_id,
                                type(retry_exc).__name__,
                            )
                    else:
                        logger.warning(
                            "reply_photo failed for product_id=%s (%s); falling back to text",
                            product_id,
                            type(exc).__name__,
                        )
                except Exception as exc:
                    logger.warning(
                        "reply_photo failed for product_id=%s (%s); falling back to text",
                        product_id,
                        type(exc).__name__,
                    )

            if not sent_photo:
                try:
                    await message.reply(
                        caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=keyboard,
                    )
                except TelegramBadRequest as exc:
                    if use_custom and is_custom_emoji_bad_request(exc):
                        plain_caption = format_photo_caption(
                            bundle, lang=lang, use_custom_emoji=False
                        )
                        plain_keyboard = build_deal_keyboard(
                            bundle, lang=lang, use_custom_emoji=False
                        )
                        await message.reply(
                            plain_caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=plain_keyboard,
                        )
                    else:
                        raise

            await db.log_request(product_id, chat_type, "ok")
    finally:
        if status_msg is not None:
            try:
                await status_msg.delete()
            except Exception:
                logger.debug("Could not delete temporary status message")
