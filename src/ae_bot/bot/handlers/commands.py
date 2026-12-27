from __future__ import annotations

import html
import logging

from aiogram import Router
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message

from ae_bot.bot.emojis import (
    EMOJI_PACK_NAME,
    is_custom_emoji_bad_request,
    replace_leading_emoji,
)
from ae_bot.bot.formatter import (
    build_language_keyboard,
    format_hot_deals,
)
from ae_bot.bot.i18n import SUPPORTED_LANGUAGES, normalize_lang, t
from ae_bot.config import Settings
from ae_bot.services.deal_service import DealService
from ae_bot.services.enrichment import CompositeEnricher
from ae_bot.storage.database import Database

logger = logging.getLogger(__name__)

router = Router(name="commands")


def _extract_command_args(message: Message, command: CommandObject | None) -> str:
    if command is not None and command.args is not None:
        return command.args.strip()
    raw_text = (message.text or "").strip()
    if not raw_text:
        return ""
    parts = raw_text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _is_admin(message: Message, settings: Settings) -> bool:
    return bool(message.from_user and message.from_user.id in settings.admin_user_ids)


async def _user_lang(message: Message, db: Database, settings: Settings) -> str:
    user_id = message.from_user.id if message.from_user else 0
    if user_id:
        saved = await db.get_user_language(user_id, settings.default_language)
        return normalize_lang(saved, settings.default_language)
    return normalize_lang(settings.default_language)


async def _reply_with_emoji_fallback(
    message: Message,
    rich_text: str,
    plain_text: str,
    *,
    use_custom: bool,
    rich_markup: object | None = None,
    plain_markup: object | None = None,
    disable_web_page_preview: bool | None = None,
) -> None:
    kwargs: dict[str, object] = {"parse_mode": ParseMode.HTML}
    if rich_markup is not None:
        kwargs["reply_markup"] = rich_markup
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview
    try:
        await message.reply(rich_text, **kwargs)  # type: ignore[arg-type]
    except TelegramBadRequest as exc:
        if use_custom and is_custom_emoji_bad_request(exc):
            fallback_kwargs: dict[str, object] = {"parse_mode": ParseMode.HTML}
            if plain_markup is not None:
                fallback_kwargs["reply_markup"] = plain_markup
            if disable_web_page_preview is not None:
                fallback_kwargs["disable_web_page_preview"] = disable_web_page_preview
            await message.reply(plain_text, **fallback_kwargs)  # type: ignore[arg-type]
        else:
            raise


@router.message(CommandStart())
async def cmd_start(message: Message, settings: Settings, db: Database) -> None:
    lang = await _user_lang(message, db, settings)
    use_custom = settings.enable_custom_emojis
    plain_text = t(lang, "welcome")
    rich_text = replace_leading_emoji(plain_text, "welcome", enabled=use_custom)
    await _reply_with_emoji_fallback(
        message,
        rich_text,
        plain_text,
        use_custom=use_custom,
        rich_markup=build_language_keyboard(product_id=None, lang=lang, use_custom_emoji=use_custom),
        plain_markup=build_language_keyboard(product_id=None, lang=lang, use_custom_emoji=False),
    )


@router.message(Command("help"))
async def cmd_help(message: Message, settings: Settings, db: Database) -> None:
    lang = await _user_lang(message, db, settings)
    await message.reply(t(lang, "help"), parse_mode=ParseMode.HTML)


@router.message(Command("lang"))
async def cmd_lang(
    message: Message,
    settings: Settings,
    db: Database,
    command: CommandObject | None = None,
) -> None:
    lang = await _user_lang(message, db, settings)
    arg = _extract_command_args(message, command).lower()
    if arg in SUPPORTED_LANGUAGES and message.from_user:
        await db.set_user_language(message.from_user.id, arg)
        await message.reply(t(arg, "lang_saved"), parse_mode=ParseMode.HTML)
        return
    use_custom = settings.enable_custom_emojis
    plain_text = t(lang, "lang_choose")
    rich_text = replace_leading_emoji(plain_text, "lang", enabled=use_custom)
    await _reply_with_emoji_fallback(
        message,
        rich_text,
        plain_text,
        use_custom=use_custom,
        rich_markup=build_language_keyboard(product_id=None, lang=lang, use_custom_emoji=use_custom),
        plain_markup=build_language_keyboard(product_id=None, lang=lang, use_custom_emoji=False),
    )


@router.message(Command("hot"))
async def cmd_hot(
    message: Message,
    settings: Settings,
    db: Database,
    deal_service: DealService,
    command: CommandObject | None = None,
) -> None:
    lang = await _user_lang(message, db, settings)
    keywords = _extract_command_args(message, command) or None
    if message.bot is not None:
        try:
            await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        except Exception:
            logger.debug("Unable to send typing chat action for /hot")
    try:
        products = await deal_service.get_hot_deals(keywords=keywords, lang=lang, limit=5)
    except Exception:
        logger.exception("Failed to fetch hot deals")
        await message.reply(t(lang, "generic_error"), parse_mode=ParseMode.HTML)
        return

    use_custom = settings.enable_custom_emojis
    rich_text = format_hot_deals(
        products, lang=lang, keywords=keywords, use_custom_emoji=use_custom
    )
    plain_text = format_hot_deals(products, lang=lang, keywords=keywords, use_custom_emoji=False)
    await _reply_with_emoji_fallback(
        message,
        rich_text,
        plain_text,
        use_custom=use_custom,
        disable_web_page_preview=True,
    )


@router.message(Command("emojiid"))
async def cmd_emojiid(message: Message) -> None:
    """Inspect custom_emoji_id values from emojis in this message or a replied-to message."""
    sources = [message]
    replied = getattr(message, "reply_to_message", None)
    if replied is not None:
        sources.append(replied)

    found: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for src in sources:
        src_text = (getattr(src, "text", None) or getattr(src, "caption", None) or "")
        src_entities = (
            getattr(src, "entities", None)
            if getattr(src, "text", None) is not None
            else getattr(src, "caption_entities", None)
        ) or []
        utf16 = src_text.encode("utf-16-le")
        for ent in src_entities:
            ent_type = str(getattr(ent, "type", "")).lower()
            cid = getattr(ent, "custom_emoji_id", None)
            if ent_type != "custom_emoji" or not cid or cid in seen_ids:
                continue
            seen_ids.add(cid)
            start = getattr(ent, "offset", 0) * 2
            end = start + getattr(ent, "length", 0) * 2
            alt = utf16[start:end].decode("utf-16-le", errors="ignore") or "✨"
            found.append((cid, alt))

    if not found:
        await message.reply(
            f"Active pack: <code>{html.escape(EMOJI_PACK_NAME)}</code>\n"
            "Send <code>/emojiid</code> followed by any Telegram Premium emojis "
            "(or reply <code>/emojiid</code> to a message containing them) to list their IDs.",
            parse_mode=ParseMode.HTML,
        )
        return

    lines = ["<b>Custom Emoji IDs:</b>"]
    for cid, alt in found:
        safe_alt = html.escape(alt)
        lines.append(
            f'• <tg-emoji emoji-id="{html.escape(cid)}">{safe_alt}</tg-emoji> '
            f"(<code>{safe_alt}</code>) → <code>{html.escape(cid)}</code>"
        )
    plain_lines = ["<b>Custom Emoji IDs:</b>"] + [
        f"• {html.escape(alt)} → <code>{html.escape(cid)}</code>" for cid, alt in found
    ]
    await _reply_with_emoji_fallback(
        message,
        "\n".join(lines),
        "\n".join(plain_lines),
        use_custom=True,
    )


@router.message(Command("myid"))
async def cmd_myid(message: Message, settings: Settings, db: Database) -> None:
    lang = await _user_lang(message, db, settings)
    user_id = message.from_user.id if message.from_user else 0
    await message.reply(
        t(lang, "myid_reply", user_id=user_id, chat_id=message.chat.id),
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("settracking"))
async def cmd_settracking(
    message: Message,
    settings: Settings,
    db: Database,
    command: CommandObject | None = None,
) -> None:
    lang = await _user_lang(message, db, settings)
    if not _is_admin(message, settings):
        await message.reply(t(lang, "admin_only"), parse_mode=ParseMode.HTML)
        return

    tracking_id = _extract_command_args(message, command)
    if not tracking_id or any(ch.isspace() for ch in tracking_id):
        await message.reply(t(lang, "admin_tracking_usage"), parse_mode=ParseMode.HTML)
        return

    await db.set_setting("tracking_id", tracking_id)
    await message.reply(
        t(lang, "admin_tracking_saved", tracking_id=html.escape(tracking_id)),
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("enrichment"))
async def cmd_enrichment(
    message: Message,
    settings: Settings,
    db: Database,
    command: CommandObject | None = None,
) -> None:
    lang = await _user_lang(message, db, settings)
    if not _is_admin(message, settings):
        await message.reply(t(lang, "admin_only"), parse_mode=ParseMode.HTML)
        return

    arg = _extract_command_args(message, command).lower()
    if arg in {"on", "true", "1", "yes"}:
        db_val = "true"
        display_state = "ON"
    elif arg in {"off", "false", "0", "no"}:
        db_val = "false"
        display_state = "OFF"
    else:
        await message.reply(t(lang, "admin_enrichment_usage"), parse_mode=ParseMode.HTML)
        return

    await db.set_setting("enrichment_enabled", db_val)
    await message.reply(
        t(lang, "admin_enrichment_saved", state=display_state),
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("stats"))
async def cmd_stats(
    message: Message,
    settings: Settings,
    db: Database,
    deal_service: DealService,
    enricher: CompositeEnricher,
) -> None:
    lang = await _user_lang(message, db, settings)
    if not _is_admin(message, settings):
        await message.reply(t(lang, "admin_only"), parse_mode=ParseMode.HTML)
        return

    stats = await db.get_stats()
    enr = enricher.status_summary()
    tracking_id = await deal_service.get_tracking_id()
    enr_override = await db.get_setting("enrichment_enabled")

    status_counts = stats.get("status_counts") or {}
    status_summary = ", ".join(
        f"{html.escape(str(k))}: {v}" for k, v in sorted(status_counts.items())
    ) or "none"

    if enr_override is not None and enr_override.strip().lower() in {"1", "true", "on", "yes"}:
        tier2_effective = True
    elif enr_override is not None and enr_override.strip().lower() in {"0", "false", "off", "no"}:
        tier2_effective = False
    else:
        tier2_effective = bool(enr.get("tier2_enabled"))

    lines = [
        t(lang, "admin_stats_title"),
        "",
        f"• Total requests: <b>{stats.get('total_requests', 0)}</b>",
        f"• Last 24h requests: <b>{stats.get('requests_24h', 0)}</b>",
        f"• Unique products: <b>{stats.get('unique_products', 0)}</b>",
        f"• Registered users: <b>{stats.get('total_users', 0)}</b>",
        f"• Status breakdown: <code>{status_summary}</code>",
        f"• Active tracking ID: <code>{html.escape(tracking_id)}</code>",
        "",
        "<b>Enricher Health:</b>",
        (
            f"• Tier 1 ({html.escape(str(enr.get('tier1_provider', '3rd-party API')))}): "
            f"<b>{'ON' if enr.get('tier1_configured') else 'OFF'}</b>"
        ),
        f"• Tier 2 (Public metadata): <b>{'ON' if tier2_effective else 'OFF'}</b>",
        f"• Runtime override: <code>{html.escape(str(enr_override or 'default'))}</code>",
        f"• Circuit breaker: <b>{'OPEN' if enr.get('circuit_open') else 'CLOSED'}</b>",
        f"• Cooldown remaining: <b>{int(enr.get('cooldown_remaining_seconds', 0))}s</b>",
    ]
    await message.reply("\n".join(lines), parse_mode=ParseMode.HTML)
