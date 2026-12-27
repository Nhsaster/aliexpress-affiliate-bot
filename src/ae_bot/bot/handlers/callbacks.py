from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from ae_bot.bot.emojis import is_custom_emoji_bad_request
from ae_bot.bot.formatter import (
    build_deal_keyboard,
    build_language_keyboard,
    format_copyable_text,
    format_photo_caption,
)
from ae_bot.bot.i18n import SUPPORTED_LANGUAGES, normalize_lang, t
from ae_bot.config import Settings
from ae_bot.services.deal_service import DealService
from ae_bot.storage.database import Database

logger = logging.getLogger(__name__)

router = Router(name="callbacks")


@router.callback_query(F.data.startswith("copy:"))
async def cb_copy_deal(
    callback: CallbackQuery,
    settings: Settings,
    db: Database,
    deal_service: DealService,
) -> None:
    data = callback.data or ""
    product_id = data.split(":", 1)[1].strip() if ":" in data else ""
    user_id = callback.from_user.id
    lang = normalize_lang(
        await db.get_user_language(user_id, settings.default_language),
        settings.default_language,
    )

    if not product_id:
        await callback.answer(t(lang, "product_not_found"), show_alert=True)
        return

    try:
        bundle = await deal_service.build_deal(product_id, lang=lang, force_refresh=False)
    except Exception:
        logger.exception("Error loading deal for copy callback product_id=%s", product_id)
        await callback.answer(t(lang, "generic_error"), show_alert=True)
        return

    if bundle is None:
        await callback.answer(t(lang, "product_not_found"), show_alert=True)
        return

    use_custom = settings.enable_custom_emojis
    text = format_copyable_text(bundle, lang=lang, use_custom_emoji=use_custom)
    if callback.message is not None:
        try:
            await callback.message.answer(
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as exc:
            if use_custom and is_custom_emoji_bad_request(exc):
                plain_text = format_copyable_text(bundle, lang=lang, use_custom_emoji=False)
                await callback.message.answer(
                    plain_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            else:
                raise
    await callback.answer()


@router.callback_query(F.data.startswith("langmenu:"))
async def cb_langmenu(
    callback: CallbackQuery,
    settings: Settings,
    db: Database,
) -> None:
    data = callback.data or ""
    product_id = data.split(":", 1)[1].strip() if ":" in data else ""
    user_id = callback.from_user.id
    lang = normalize_lang(
        await db.get_user_language(user_id, settings.default_language),
        settings.default_language,
    )

    if callback.message is not None:
        use_custom = settings.enable_custom_emojis
        keyboard = build_language_keyboard(
            product_id=product_id or None,
            lang=lang,
            use_custom_emoji=use_custom,
        )
        try:
            await callback.message.edit_reply_markup(reply_markup=keyboard)
        except TelegramBadRequest as exc:
            if use_custom and is_custom_emoji_bad_request(exc):
                plain_kb = build_language_keyboard(
                    product_id=product_id or None,
                    lang=lang,
                    use_custom_emoji=False,
                )
                await callback.message.edit_reply_markup(reply_markup=plain_kb)
            elif "message is not modified" not in str(exc).lower():
                logger.warning("Could not open language menu: %s", exc)
    await callback.answer()


@router.callback_query(F.data.startswith("setlang:"))
async def cb_setlang(
    callback: CallbackQuery,
    settings: Settings,
    db: Database,
    deal_service: DealService,
) -> None:
    data = callback.data or ""
    parts = data.split(":")
    new_lang = parts[1].strip().lower() if len(parts) >= 2 else ""
    product_id = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else None

    if new_lang not in SUPPORTED_LANGUAGES:
        await callback.answer("Unsupported language", show_alert=True)
        return

    await db.set_user_language(callback.from_user.id, new_lang)

    if product_id and callback.message is not None:
        try:
            bundle = await deal_service.build_deal(product_id, lang=new_lang, force_refresh=False)
        except Exception:
            logger.exception("Failed to rebuild deal for setlang product_id=%s", product_id)
            bundle = None

        if bundle is not None:
            use_custom = settings.enable_custom_emojis
            caption = format_photo_caption(bundle, lang=new_lang, use_custom_emoji=use_custom)
            keyboard = build_deal_keyboard(bundle, lang=new_lang, use_custom_emoji=use_custom)
            has_media = bool(getattr(callback.message, "photo", None)) or (
                getattr(callback.message, "caption", None) is not None
            )
            try:
                if has_media:
                    await callback.message.edit_caption(
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=keyboard,
                    )
                else:
                    await callback.message.edit_text(
                        text=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=keyboard,
                    )
            except TelegramBadRequest as exc:
                if use_custom and is_custom_emoji_bad_request(exc):
                    plain_caption = format_photo_caption(
                        bundle, lang=new_lang, use_custom_emoji=False
                    )
                    plain_kb = build_deal_keyboard(bundle, lang=new_lang, use_custom_emoji=False)
                    if has_media:
                        await callback.message.edit_caption(
                            caption=plain_caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=plain_kb,
                        )
                    else:
                        await callback.message.edit_text(
                            text=plain_caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=plain_kb,
                        )
                elif "message is not modified" not in str(exc).lower():
                    logger.warning("Could not re-render deal in place: %s", exc)
        await callback.answer(t(new_lang, "lang_saved_toast"))
        return

    await callback.answer(t(new_lang, "lang_saved_toast"))
    if callback.message is not None:
        try:
            await callback.message.edit_text(
                t(new_lang, "lang_saved"),
                parse_mode=ParseMode.HTML,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                logger.debug("Could not edit language confirmation message: %s", exc)
