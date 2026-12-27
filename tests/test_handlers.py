from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject
from aiogram.methods import SendPhoto
from pydantic import SecretStr

from ae_bot.aliexpress.models import (
    AffiliateLinks,
    AlgeriaInsights,
    EnrichedProductBundle,
    EnrichmentResult,
    ProductDetail,
)
from ae_bot.bot.handlers.callbacks import (
    cb_copy_deal,
    cb_langmenu,
    cb_setlang,
)
from ae_bot.bot.handlers.commands import (
    cmd_emojiid,
    cmd_enrichment,
    cmd_help,
    cmd_hot,
    cmd_lang,
    cmd_myid,
    cmd_settracking,
    cmd_start,
    cmd_stats,
)
from ae_bot.bot.handlers.links import cooldown_tracker, handle_links_message
from ae_bot.bot.i18n import t
from ae_bot.config import Settings
from ae_bot.services.link_extractor import LinkExtractor
from ae_bot.storage.database import Database


def _make_settings(*, admin_ids: str = "1001", cooldown: float = 0.0) -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token=SecretStr("123456789:FAKE_HANDLER_BOT_TOKEN"),
        aliexpress_app_key="888888",
        aliexpress_app_secret=SecretStr("FAKE_HANDLER_APP_SECRET"),
        aliexpress_tracking_id="default_dz",
        admin_user_ids_raw=admin_ids,
        user_cooldown_seconds=cooldown,
        max_links_per_message=2,
        db_path=":memory:",
    )


def _sample_bundle(product_id: str = "1005006123456789") -> EnrichedProductBundle:
    return EnrichedProductBundle(
        product_id=product_id,
        product=ProductDetail(
            product_id=product_id,
            product_title="Anker Soundcore Q30 Headphones",
            product_main_image_url="https://ae01.alicdn.com/kf/q30.jpg",
            target_sale_price=59.99,
            target_original_price=79.99,
            lastest_volume=900,
            shop_name="Anker Official Store",
        ),
        links=AffiliateLinks(
            direct=f"https://s.click.aliexpress.com/e/_direct_{product_id}",
            coins_direct=f"https://s.click.aliexpress.com/e/_coins_{product_id}",
            coins_hub=f"https://s.click.aliexpress.com/e/_hub_{product_id}",
            bundle_deals=f"https://s.click.aliexpress.com/e/_bundle_{product_id}",
            super_deals=f"https://s.click.aliexpress.com/e/_super_{product_id}",
            is_monetized=True,
        ),
        enrichment=EnrichmentResult(
            coins_discount_percent=10.0,
            coins_price_usd=53.99,
            is_bundle_deal=None,
            store_positive_rate=98.4,
            source="direct_public",
        ),
        algeria=AlgeriaInsights(
            shipping_fee_usd=0.0,
            is_free_shipping=True,
            delivery_days_text="12-18",
        ),
    )


def _make_message(
    *,
    text: str | None = None,
    caption: str | None = None,
    entities: list[Any] | None = None,
    caption_entities: list[Any] | None = None,
    user_id: int = 2002,
    chat_id: int = 2002,
    chat_type: str = "private",
    has_photo: bool = False,
) -> MagicMock:
    msg = MagicMock()
    msg.text = text
    msg.caption = caption
    msg.entities = entities
    msg.caption_entities = caption_entities
    msg.photo = [SimpleNamespace(file_id="ph1")] if has_photo else None
    msg.from_user = SimpleNamespace(id=user_id)
    msg.chat = SimpleNamespace(id=chat_id, type=chat_type)
    msg.bot = MagicMock()
    msg.bot.send_chat_action = AsyncMock()

    status_msg = MagicMock()
    status_msg.delete = AsyncMock()
    msg.reply = AsyncMock(return_value=status_msg)
    msg.reply_photo = AsyncMock()
    msg.answer = AsyncMock()
    msg.edit_caption = AsyncMock()
    msg.edit_text = AsyncMock()
    msg.edit_reply_markup = AsyncMock()
    msg._status_msg = status_msg
    return msg


def _make_callback(
    data: str,
    *,
    user_id: int = 2002,
    has_photo: bool = True,
    caption: str | None = "Old caption",
) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.from_user = SimpleNamespace(id=user_id)
    cb.message = _make_message(
        text=None if has_photo else "Old text",
        caption=caption if has_photo else None,
        has_photo=has_photo,
        user_id=user_id,
    )
    cb.answer = AsyncMock()
    return cb


@pytest.fixture
async def db():
    database = Database(":memory:")
    await database.init()
    yield database
    await database.close()


@pytest.fixture(autouse=True)
def _reset_cooldown() -> None:
    cooldown_tracker.clear()


# ---------------------------------------------------------------------------
# Link Handler Tests
# ---------------------------------------------------------------------------


async def test_links_handler_private_url_sends_photo_and_logs(db: Database) -> None:
    settings = _make_settings()
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=_sample_bundle("1005006123456789"))

    msg = _make_message(
        text="Check out https://www.aliexpress.com/item/1005006123456789.html",
        chat_type="private",
    )

    await handle_links_message(
        msg,
        settings=settings,
        db=db,
        link_extractor=extractor,
        deal_service=deal_service,
    )

    msg.bot.send_chat_action.assert_awaited_once()
    msg.reply_photo.assert_awaited_once()
    photo_kwargs = msg.reply_photo.await_args.kwargs
    assert photo_kwargs["photo"] == "https://ae01.alicdn.com/kf/q30.jpg"
    assert "$59.99" in photo_kwargs["caption"]
    assert photo_kwargs["reply_markup"] is not None
    msg._status_msg.delete.assert_awaited_once()

    stats = await db.get_stats()
    assert stats["total_requests"] == 1
    assert stats["status_counts"]["ok"] == 1


async def test_links_handler_photo_failure_falls_back_to_text(db: Database) -> None:
    settings = _make_settings()
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=_sample_bundle("1005006123456789"))

    msg = _make_message(
        text="https://www.aliexpress.com/item/1005006123456789.html",
        chat_type="private",
    )
    msg.reply_photo = AsyncMock(side_effect=RuntimeError("Telegram failed to fetch image"))

    await handle_links_message(
        msg,
        settings=settings,
        db=db,
        link_extractor=extractor,
        deal_service=deal_service,
    )

    # reply called twice: searching status + text fallback deal card
    assert msg.reply.await_count == 2
    fallback_text = msg.reply.await_args_list[1].args[0]
    assert "Anker Soundcore Q30" in fallback_text
    assert msg.reply.await_args_list[1].kwargs["reply_markup"] is not None
    msg._status_msg.delete.assert_awaited_once()


async def test_links_handler_ignores_unrelated_group_messages_and_bare_ids(db: Database) -> None:
    settings = _make_settings()
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock()

    # Unrelated group chat message
    msg1 = _make_message(text="Salam khouya wach rak?", chat_type="supergroup")
    await handle_links_message(
        msg1, settings=settings, db=db, link_extractor=extractor, deal_service=deal_service
    )

    # Bare 13-digit number in group chat (must NOT trigger!)
    msg2 = _make_message(text="Order ref 1005006123456789", chat_type="group")
    await handle_links_message(
        msg2, settings=settings, db=db, link_extractor=extractor, deal_service=deal_service
    )

    deal_service.build_deal.assert_not_awaited()
    msg1.reply.assert_not_awaited()
    msg2.reply.assert_not_awaited()


async def test_links_handler_accepts_bare_id_in_private_and_enforces_max_links(db: Database) -> None:
    settings = _make_settings()  # max_links_per_message = 2
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(
        side_effect=lambda pid, lang="ar", force_refresh=False: _sample_bundle(pid)
    )

    msg = _make_message(
        text="1005001111111111 1005002222222222 1005003333333333",
        chat_type="private",
    )
    await handle_links_message(
        msg, settings=settings, db=db, link_extractor=extractor, deal_service=deal_service
    )

    assert deal_service.build_deal.await_count == 2
    assert msg.reply_photo.await_count == 2


async def test_links_handler_cooldown_blocks_rapid_repeat(db: Database) -> None:
    settings = _make_settings(cooldown=30.0)
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=_sample_bundle("1005006123456789"))

    msg1 = _make_message(
        text="https://www.aliexpress.com/item/1005006123456789.html",
        user_id=777,
        chat_type="private",
    )
    msg2 = _make_message(
        text="https://www.aliexpress.com/item/1005006123456789.html",
        user_id=777,
        chat_type="private",
    )

    await handle_links_message(
        msg1, settings=settings, db=db, link_extractor=extractor, deal_service=deal_service
    )
    await handle_links_message(
        msg2, settings=settings, db=db, link_extractor=extractor, deal_service=deal_service
    )

    assert deal_service.build_deal.await_count == 1
    msg2.reply.assert_awaited_once()
    assert "⏳" in msg2.reply.await_args.args[0]


async def test_links_handler_product_not_found(db: Database) -> None:
    settings = _make_settings()
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=None)

    msg = _make_message(
        text="https://www.aliexpress.com/item/1005006123456789.html",
        chat_type="private",
    )
    await handle_links_message(
        msg, settings=settings, db=db, link_extractor=extractor, deal_service=deal_service
    )

    assert msg.reply.await_count == 2
    assert msg.reply.await_args_list[1].args[0] == t("ar", "product_not_found")
    stats = await db.get_stats()
    assert stats["status_counts"]["not_found"] == 1


# ---------------------------------------------------------------------------
# User Commands Tests
# ---------------------------------------------------------------------------


async def test_user_commands_start_help_lang_coupons_hot_myid(db: Database) -> None:
    settings = _make_settings()
    deal_service = MagicMock()
    deal_service.get_hot_deals = AsyncMock(
        return_value=[
            ProductDetail(
                product_id="1005005555555555",
                product_title="Ugreen 100W USB-C Cable",
                target_sale_price=8.99,
                promotion_link="https://s.click.aliexpress.com/e/_ugreen",
            )
        ]
    )

    # /start
    m_start = _make_message(text="/start", user_id=501)
    await cmd_start(m_start, settings=settings, db=db)
    assert "AliExpress" in m_start.reply.await_args.args[0]
    assert m_start.reply.await_args.kwargs["reply_markup"] is not None

    # /help
    m_help = _make_message(text="/help", user_id=501)
    await cmd_help(m_help, settings=settings, db=db)
    assert "Coins Hub" in m_help.reply.await_args.args[0]

    # /lang fr (inline arg sets language directly)
    m_lang_arg = _make_message(text="/lang fr", user_id=501)
    await cmd_lang(
        m_lang_arg,
        settings=settings,
        db=db,
        command=CommandObject(prefix="/", command="lang", args="fr"),
    )
    assert await db.get_user_language(501) == "fr"
    assert "Français" in m_lang_arg.reply.await_args.args[0]

    # /lang without args shows picker in French
    m_lang_menu = _make_message(text="/lang", user_id=501)
    await cmd_lang(
        m_lang_menu,
        settings=settings,
        db=db,
        command=CommandObject(prefix="/", command="lang", args=None),
    )
    assert m_lang_menu.reply.await_args.kwargs["reply_markup"] is not None

    # /hot cable
    m_hot = _make_message(text="/hot cable", user_id=501)
    await cmd_hot(
        m_hot,
        settings=settings,
        db=db,
        deal_service=deal_service,
        command=CommandObject(prefix="/", command="hot", args="cable"),
    )
    deal_service.get_hot_deals.assert_awaited_once_with(keywords="cable", lang="fr", limit=5)
    assert "Ugreen 100W" in m_hot.reply.await_args.args[0]

    # /myid
    m_myid = _make_message(text="/myid", user_id=501, chat_id=-100999)
    await cmd_myid(m_myid, settings=settings, db=db)
    reply_text = m_myid.reply.await_args.args[0]
    assert "501" in reply_text
    assert "-100999" in reply_text


# ---------------------------------------------------------------------------
# Admin Guard & Admin Commands Tests
# ---------------------------------------------------------------------------


async def test_admin_guard_rejects_non_admin(db: Database) -> None:
    settings = _make_settings(admin_ids="1001")
    deal_service = MagicMock()
    deal_service.get_tracking_id = AsyncMock(return_value="default_dz")
    enricher = MagicMock()
    enricher.status_summary.return_value = {
        "tier1_configured": False,
        "tier2_enabled": True,
        "circuit_open": False,
        "cooldown_remaining_seconds": 0,
    }

    non_admin_id = 9999
    m2 = _make_message(text="/settracking hacked", user_id=non_admin_id)
    await cmd_settracking(
        m2,
        settings=settings,
        db=db,
        command=CommandObject(prefix="/", command="settracking", args="hacked"),
    )
    assert m2.reply.await_args.args[0] == t("ar", "admin_only")
    assert await db.get_setting("tracking_id") is None

    m3 = _make_message(text="/enrichment off", user_id=non_admin_id)
    await cmd_enrichment(
        m3,
        settings=settings,
        db=db,
        command=CommandObject(prefix="/", command="enrichment", args="off"),
    )
    assert await db.get_setting("enrichment_enabled") is None

    m4 = _make_message(text="/stats", user_id=non_admin_id)
    await cmd_stats(
        m4, settings=settings, db=db, deal_service=deal_service, enricher=enricher
    )
    assert m4.reply.await_args.args[0] == t("ar", "admin_only")


async def test_admin_commands_succeed_for_authorized_admin(db: Database) -> None:
    settings = _make_settings(admin_ids="1001,1002")
    deal_service = MagicMock()
    deal_service.get_tracking_id = AsyncMock(return_value="dz_promo_2026")
    enricher = MagicMock()
    enricher.status_summary.return_value = {
        "tier1_configured": True,
        "tier2_enabled": False,
        "circuit_open": True,
        "cooldown_remaining_seconds": 420,
    }

    # /settracking
    m_track = _make_message(text="/settracking dz_promo_2026", user_id=1002)
    await cmd_settracking(
        m_track,
        settings=settings,
        db=db,
        command=CommandObject(prefix="/", command="settracking", args="dz_promo_2026"),
    )
    assert await db.get_setting("tracking_id") == "dz_promo_2026"

    # /enrichment off & on
    m_off = _make_message(text="/enrichment off", user_id=1001)
    await cmd_enrichment(
        m_off,
        settings=settings,
        db=db,
        command=CommandObject(prefix="/", command="enrichment", args="off"),
    )
    assert await db.get_setting("enrichment_enabled") == "false"

    m_on = _make_message(text="/enrichment on", user_id=1001)
    await cmd_enrichment(
        m_on,
        settings=settings,
        db=db,
        command=CommandObject(prefix="/", command="enrichment", args="on"),
    )
    assert await db.get_setting("enrichment_enabled") == "true"

    # /stats (must show metrics + circuit breaker, zero secrets)
    await db.log_request("1005001111111111", "private", "ok")
    m_stats = _make_message(text="/stats", user_id=1001)
    await cmd_stats(
        m_stats, settings=settings, db=db, deal_service=deal_service, enricher=enricher
    )
    stats_text = m_stats.reply.await_args.args[0]
    assert "dz_promo_2026" in stats_text
    assert "OPEN" in stats_text
    assert "420s" in stats_text
    assert "FAKE_HANDLER_BOT_TOKEN" not in stats_text
    assert "FAKE_HANDLER_APP_SECRET" not in stats_text


# ---------------------------------------------------------------------------
# Callback Query Handlers Tests
# ---------------------------------------------------------------------------


async def test_callbacks_copy_coupons_langmenu_and_setlang(db: Database) -> None:
    settings = _make_settings()
    bundle = _sample_bundle("1005006123456789")
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=bundle)

    # 1. copy:<product_id>
    cb_copy = _make_callback("copy:1005006123456789", user_id=3003)
    await cb_copy_deal(cb_copy, settings=settings, db=db, deal_service=deal_service)
    cb_copy.message.answer.assert_awaited_once()
    copy_kwargs = cb_copy.message.answer.await_args.kwargs
    assert copy_kwargs["disable_web_page_preview"] is True
    assert "https://s.click.aliexpress.com/e/_coins_1005006123456789" in (
        cb_copy.message.answer.await_args.args[0]
    )
    cb_copy.answer.assert_awaited_once()

    # 2. langmenu:<product_id> shows 3 language buttons with product_id attached
    cb_lm = _make_callback("langmenu:1005006123456789", user_id=3003)
    await cb_langmenu(cb_lm, settings=settings, db=db)
    lm_markup = cb_lm.message.edit_reply_markup.await_args.kwargs["reply_markup"]
    lm_cbs = [b.callback_data for row in lm_markup.inline_keyboard for b in row]
    assert lm_cbs == [
        "setlang:ar:1005006123456789",
        "setlang:dz:1005006123456789",
        "setlang:fr:1005006123456789",
    ]
    cb_lm.answer.assert_awaited_once()

    # 4. setlang:fr:<product_id> on photo card re-renders via edit_caption in place
    cb_sl_photo = _make_callback("setlang:fr:1005006123456789", user_id=3003, has_photo=True)
    await cb_setlang(cb_sl_photo, settings=settings, db=db, deal_service=deal_service)
    assert await db.get_user_language(3003) == "fr"
    cb_sl_photo.message.edit_caption.assert_awaited_once()
    assert "Livraison gratuite" in cb_sl_photo.message.edit_caption.await_args.kwargs["caption"]
    cb_sl_photo.answer.assert_awaited_once()

    # 5. setlang:dz:<product_id> on text fallback card re-renders via edit_text in place
    cb_sl_text = _make_callback("setlang:dz:1005006123456789", user_id=3003, has_photo=False)
    await cb_setlang(cb_sl_text, settings=settings, db=db, deal_service=deal_service)
    assert await db.get_user_language(3003) == "dz"
    cb_sl_text.message.edit_text.assert_awaited_once()
    assert "باطل" in cb_sl_text.message.edit_text.await_args.kwargs["text"]

    # 6. setlang:ar (without product_id, from /start or /lang)
    cb_sl_plain = _make_callback("setlang:ar", user_id=3003, has_photo=False)
    await cb_setlang(cb_sl_plain, settings=settings, db=db, deal_service=deal_service)
    assert await db.get_user_language(3003) == "ar"
    cb_sl_plain.message.edit_text.assert_awaited_once()
    assert cb_sl_plain.message.edit_text.await_args.args[0] == t("ar", "lang_saved")


async def test_links_handler_caption_with_text_link_entity(db: Database) -> None:
    settings = _make_settings()
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=_sample_bundle("1005007777777777"))

    caption_entity = SimpleNamespace(
        type="text_link",
        url="https://www.aliexpress.com/item/1005007777777777.html",
        offset=0,
        length=4,
    )
    msg = _make_message(
        text=None,
        caption="Deal photo!",
        caption_entities=[caption_entity],
        chat_type="supergroup",
        has_photo=True,
    )

    await handle_links_message(
        msg,
        settings=settings,
        db=db,
        link_extractor=extractor,
        deal_service=deal_service,
    )

    deal_service.build_deal.assert_awaited_once_with(
        "1005007777777777", lang="ar", force_refresh=False
    )
    msg.reply_photo.assert_awaited_once()


async def test_main_dispatcher_wiring_and_commands_menu(db: Database) -> None:
    from ae_bot.main import configure_bot_commands, create_dispatcher

    settings = _make_settings()
    extractor = LinkExtractor(db=db)
    enricher = MagicMock()
    deal_service = MagicMock()

    dp = create_dispatcher(
        settings=settings,
        db=db,
        link_extractor=extractor,
        deal_service=deal_service,
        enricher=enricher,
    )
    assert [r.name for r in dp.sub_routers] == ["commands", "callbacks", "links"]
    assert dp.workflow_data["settings"] is settings
    assert dp.workflow_data["db"] is db
    assert dp.workflow_data["link_extractor"] is extractor
    assert dp.workflow_data["deal_service"] is deal_service
    assert dp.workflow_data["enricher"] is enricher

    mock_bot = MagicMock()
    mock_bot.set_my_commands = AsyncMock()
    await configure_bot_commands(mock_bot)
    mock_bot.set_my_commands.assert_awaited_once()
    registered = [c.command for c in mock_bot.set_my_commands.await_args.args[0]]
    assert registered == ["start", "help", "lang", "hot", "myid"]


@pytest.mark.parametrize("lang", ("ar", "dz", "fr"))
async def test_setlang_callback_toast_has_no_html_tags(db: Database, lang: str) -> None:
    settings = _make_settings()
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=_sample_bundle("1005006123456789"))

    # Case 1: setlang:<lang>:<product_id>
    cb_deal = _make_callback(f"setlang:{lang}:1005006123456789", user_id=4100, has_photo=True)
    await cb_setlang(cb_deal, settings=settings, db=db, deal_service=deal_service)
    toast_deal = cb_deal.answer.await_args.args[0]
    assert toast_deal
    assert "<" not in toast_deal
    assert ">" not in toast_deal

    # Case 2: setlang:<lang> (standalone from /start or /lang)
    cb_plain = _make_callback(f"setlang:{lang}", user_id=4100, has_photo=False)
    await cb_setlang(cb_plain, settings=settings, db=db, deal_service=deal_service)
    toast_plain = cb_plain.answer.await_args.args[0]
    assert toast_plain
    assert "<" not in toast_plain
    assert ">" not in toast_plain
    # edit_text still receives HTML-formatted lang_saved
    assert cb_plain.message.edit_text.await_args.args[0] == t(lang, "lang_saved")


async def test_run_bot_isolates_api_and_web_http_clients_and_closes_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ae_bot.main as main_mod

    settings = _make_settings()
    captured: dict[str, Any] = {}

    class _FakeDispatcher:
        def resolve_used_update_types(self) -> list[str]:
            return ["message", "callback_query"]

        async def start_polling(self, bot: Any, allowed_updates: Any = None) -> None:
            captured["polled"] = True

    def _fake_create_dispatcher(**kwargs: Any) -> _FakeDispatcher:
        captured.update(kwargs)
        return _FakeDispatcher()

    fake_bot = MagicMock()
    fake_bot.set_my_commands = AsyncMock()
    fake_bot.session = MagicMock()
    fake_bot.session.close = AsyncMock()

    monkeypatch.setattr(main_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(main_mod, "setup_logging", lambda _s: None)
    monkeypatch.setattr(main_mod, "Bot", lambda **_kw: fake_bot)
    monkeypatch.setattr(main_mod, "create_dispatcher", _fake_create_dispatcher)

    await main_mod.run_bot()

    assert captured.get("polled") is True
    api_http = captured["deal_service"]._api_client._client
    web_http_extractor = captured["link_extractor"]._client
    web_http_enricher = captured["enricher"]._tier2._client

    assert api_http is not web_http_extractor
    assert api_http is not web_http_enricher
    assert web_http_extractor is not web_http_enricher
    assert api_http.is_closed is True
    assert web_http_extractor.is_closed is True
    assert web_http_enricher.is_closed is True
    fake_bot.session.close.assert_awaited_once()


async def test_links_handler_passes_message_text_for_shared_product_title(db: Database) -> None:
    settings = _make_settings()
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=_sample_bundle("1005009992121125"))

    share_text = (
        "I just found this on AliExpress: US $8.52 | "
        "ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0 "
        "https://www.aliexpress.com/item/1005009992121125.html"
    )
    msg = _make_message(text=share_text, chat_type="private")

    await handle_links_message(
        msg,
        settings=settings,
        db=db,
        link_extractor=extractor,
        deal_service=deal_service,
    )

    deal_service.build_deal.assert_awaited_once_with(
        "1005009992121125",
        lang="ar",
        force_refresh=False,
        message_text=share_text,
    )


async def test_links_handler_falls_back_to_plain_emoji_on_custom_emoji_bad_request(
    db: Database,
) -> None:
    settings = _make_settings()
    extractor = LinkExtractor(db=db)
    deal_service = MagicMock()
    deal_service.build_deal = AsyncMock(return_value=_sample_bundle("1005006123456789"))

    msg = _make_message(
        text="https://www.aliexpress.com/item/1005006123456789.html",
        chat_type="channel",
    )
    bad_req = TelegramBadRequest(
        method=SendPhoto(chat_id=1, photo="x"),
        message="Bad Request: DOCUMENT_INVALID custom_emoji not allowed",
    )
    msg.reply_photo = AsyncMock(side_effect=[bad_req, None])

    await handle_links_message(
        msg,
        settings=settings,
        db=db,
        link_extractor=extractor,
        deal_service=deal_service,
    )

    assert msg.reply_photo.await_count == 2
    first_caption = msg.reply_photo.await_args_list[0].kwargs["caption"]
    second_caption = msg.reply_photo.await_args_list[1].kwargs["caption"]
    assert "<tg-emoji emoji-id=" in first_caption
    assert "<tg-emoji" not in second_caption
    second_kb = msg.reply_photo.await_args_list[1].kwargs["reply_markup"]
    assert all(
        b.icon_custom_emoji_id is None
        for row in second_kb.inline_keyboard
        for b in row
    )


async def test_cmd_emojiid_extracts_custom_emoji_ids() -> None:
    text = "/emojiid 💰⚡"
    # UTF-16 offsets: "/emojiid " = 9 units; 💰 = 2 units (offset 9, len 2); ⚡ = 1 unit (offset 11, len 1)
    entities = [
        SimpleNamespace(
            type="custom_emoji",
            offset=9,
            length=2,
            custom_emoji_id="6267068789146260253",
        ),
        SimpleNamespace(
            type="custom_emoji",
            offset=11,
            length=1,
            custom_emoji_id="6284971355297290197",
        ),
    ]
    msg = _make_message(text=text, entities=entities)
    msg.reply_to_message = None

    await cmd_emojiid(msg)

    reply_text = msg.reply.await_args.args[0]
    assert "6267068789146260253" in reply_text
    assert "6284971355297290197" in reply_text
    assert '<tg-emoji emoji-id="6267068789146260253">' in reply_text



