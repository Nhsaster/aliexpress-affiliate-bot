from __future__ import annotations

import logging
import re
from html.parser import HTMLParser

import pytest
from pydantic import SecretStr

from ae_bot.aliexpress.models import (
    AffiliateLinks,
    AlgeriaInsights,
    CouponRecord,
    EnrichedProductBundle,
    EnrichmentResult,
    ProductDetail,
    ShippingInfo,
    SkuDetailResponse,
)
from ae_bot.bot.emojis import (
    CUSTOM_EMOJIS,
    EMOJI_PACK_NAME,
    ce,
    emoji_id,
    replace_leading_emoji,
    strip_button_leading_emoji,
)
from ae_bot.bot.formatter import (
    MAX_CAPTION_LENGTH,
    build_deal_keyboard,
    build_language_keyboard,
    format_copyable_text,
    format_hot_deals,
    format_photo_caption,
    telegram_text_length,
)
from ae_bot.bot.i18n import LRI, MESSAGES, PDI, SUPPORTED_LANGUAGES, t, usd
from ae_bot.config import Settings
from ae_bot.logging_utils import SecretRedactingFilter
from ae_bot.services.algeria_rules import analyze_algeria_insights

_FORBIDDEN_DZD_RE = re.compile(r"\b(DZD|DA|dinar|dinars)\b|دينار|دج", re.IGNORECASE)
_BROKEN_PLACEHOLDER_PATTERNS = (
    "المعلومة غير متوفرة",
    "$ )",
    "None",
    "N/A",
    "تحقق عبر رابط",
    "تحقق داخل صفحة",
    "شوفو في رابط",
    "شوفو في صفحة",
    "voir via",
    "voir dans",
    "غير متاح ضمن الباندل",
    "ما راهوش في عروض الباندل",
    "non éligible Bundle Deals",
)


class _TagBalanceChecker(HTMLParser):
    """Simple HTML tag stack validator for Telegram HTML subset."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"Mismatched closing tag </{tag}>; stack={self.stack}")
        else:
            self.stack.pop()


def _assert_valid_telegram_html(markup: str) -> None:
    parser = _TagBalanceChecker()
    parser.feed(markup)
    parser.close()
    assert not parser.errors, f"HTML errors: {parser.errors}"
    assert not parser.stack, f"Unclosed HTML tags: {parser.stack}"


def _make_settings() -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token=SecretStr("123456789:FAKE_TEST_BOT_TOKEN_XYZ"),
        aliexpress_app_key="999999",
        aliexpress_app_secret=SecretStr("FAKE_TEST_APP_SECRET_999"),
        aliexpress_tracking_id="dz_test_track",
    )


def _make_bundle(
    *,
    title: str = "Xiaomi Redmi Buds 6 Pro Wireless Earbuds",
    price: float | None = 49.99,
    original_price: float | None = 79.99,
    discount: str | None = "38%",
    evaluate_rate: str | None = "97.5%",
    lastest_volume: int | None = 1250,
    shop_name: str | None = "Xiaomi Global Store",
    sku_detail: SkuDetailResponse | None = None,
    enrichment: EnrichmentResult | None = None,
    algeria: AlgeriaInsights | None = None,
    is_monetized: bool = True,
    similar_products: list[ProductDetail] | None = None,
) -> EnrichedProductBundle:
    product = ProductDetail(
        product_id="1005006123456789",
        product_title=title,
        product_main_image_url="https://ae01.alicdn.com/kf/sample.jpg",
        target_sale_price=price,
        target_original_price=original_price,
        discount=discount,
        evaluate_rate=evaluate_rate,
        lastest_volume=lastest_volume,
        shop_name=shop_name,
    )
    links = AffiliateLinks(
        direct="https://s.click.aliexpress.com/e/_direct1",
        coins_direct="https://s.click.aliexpress.com/e/_coins1",
        coins_hub="https://s.click.aliexpress.com/e/_coinshub1",
        bundle_deals="https://s.click.aliexpress.com/e/_bundle1",
        super_deals="https://s.click.aliexpress.com/e/_super1",
        is_monetized=is_monetized,
    )
    return EnrichedProductBundle(
        product_id=product.product_id,
        product=product,
        links=links,
        sku_detail=sku_detail,
        enrichment=enrichment or EnrichmentResult.empty(),
        algeria=algeria or AlgeriaInsights(),
        similar_products=similar_products or [],
    )


# ---------------------------------------------------------------------------
# Localization & USD-Only Verification
# ---------------------------------------------------------------------------


def test_i18n_key_parity_and_strictly_usd_only() -> None:
    ar_keys = set(MESSAGES["ar"].keys())
    for lang in SUPPORTED_LANGUAGES:
        assert set(MESSAGES[lang].keys()) == ar_keys, f"Key mismatch for locale {lang}"
        for key, value in MESSAGES[lang].items():
            assert not _FORBIDDEN_DZD_RE.search(value), (
                f"Forbidden DZD/dinar reference found in locale={lang} key={key}: {value}"
            )
            for forbidden in _BROKEN_PLACEHOLDER_PATTERNS:
                assert forbidden not in value, (
                    f"Forbidden placeholder {forbidden!r} in locale={lang} key={key}: {value}"
                )


def test_i18n_fallback_and_rtl_safe_usd() -> None:
    assert t("unknown_locale", "searching") == MESSAGES["ar"]["searching"]
    assert usd(135.7) == f"{LRI}$135.70{PDI}"
    assert usd(0.0) == f"{LRI}$0.00{PDI}"
    assert usd(-5.5) == f"{LRI}-$5.50{PDI}"


# ---------------------------------------------------------------------------
# Caption Formatting, 1024 Limit, HTML Escaping, Zero Broken Placeholders
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lang", SUPPORTED_LANGUAGES)
def test_caption_strict_1024_limit_and_html_safety(lang: str) -> None:
    huge_title = "Ultra <script>alert(1)</script> & Super Long Product Title " * 40
    bundle = _make_bundle(
        title=huge_title,
        price=420.0,
        original_price=600.0,
        shop_name="Mega <Best> & Deals Official Store " * 4,
        sku_detail=SkuDetailResponse(
            product_id="1005006123456789",
            product_score=4.9,
            review_number=1842,
            order_number=5400,
        ),
        enrichment=EnrichmentResult(
            coins_discount_percent=12.0,
            coins_price_usd=369.60,
            is_bundle_deal=True,
            bundle_price_usd=399.00,
            store_positive_rate=98.7,
            source="direct_public",
        ),
        algeria=AlgeriaInsights(
            shipping_fee_usd=18.50,
            is_free_shipping=False,
            is_high_shipping_trap=True,
            delivery_days_text="15-25",
            customs_warning=True,
            restricted_keywords_matched=["drone", "quadcopter", "uav"],
            matched_coupons=[
                CouponRecord(code="DZ50", discount_usd=50.0, min_spend_usd=359.0, label="Big")
            ],
        ),
        is_monetized=False,
        similar_products=[
            ProductDetail(
                product_id="1005009999999991",
                product_title="Alternative Product A & B <Special>",
                target_sale_price=199.0,
                promotion_link="https://s.click.aliexpress.com/e/_sim1?a=1&b=2",
            )
        ],
    )

    # Custom emoji mode (default): parsed Telegram length strictly <= 1024, title preserved
    caption = format_photo_caption(bundle, lang=lang, use_custom_emoji=True)
    assert telegram_text_length(caption) <= MAX_CAPTION_LENGTH
    assert "<tg-emoji emoji-id=" in caption
    assert "<script>" not in caption
    assert "&lt;script&gt;" in caption
    assert not _FORBIDDEN_DZD_RE.search(caption)
    _assert_valid_telegram_html(caption)

    # Plain emoji fallback mode: raw length AND parsed length strictly <= 1024
    plain_caption = format_photo_caption(bundle, lang=lang, use_custom_emoji=False)
    assert len(plain_caption) <= MAX_CAPTION_LENGTH
    assert telegram_text_length(plain_caption) <= MAX_CAPTION_LENGTH
    assert "<tg-emoji" not in plain_caption
    assert "<script>" not in plain_caption
    assert "&lt;script&gt;" in plain_caption
    assert not _FORBIDDEN_DZD_RE.search(plain_caption)
    _assert_valid_telegram_html(plain_caption)


@pytest.mark.parametrize("lang", SUPPORTED_LANGUAGES)
def test_real_numbers_only_no_empty_placeholder_walls(lang: str) -> None:
    # 1. Known base price + empty enrichment:
    #    - Base price and Coins (with real base price + in-app note) are shown.
    #    - SuperDeals, Welcome Deal, and Bundle lines are OMITTED (zero text placeholder walls!).
    bundle = _make_bundle(
        price=8.52,
        original_price=9.14,
        discount="7%",
        evaluate_rate="96.4%",
        shop_name="Clean Tech Store",
        enrichment=EnrichmentResult.empty(),
        algeria=AlgeriaInsights(),
    )

    caption = format_photo_caption(bundle, lang=lang, use_custom_emoji=False)
    copyable = format_copyable_text(bundle, lang=lang, use_custom_emoji=False)

    for output in (caption, copyable):
        for forbidden in _BROKEN_PLACEHOLDER_PATTERNS:
            assert forbidden not in output
        assert not _FORBIDDEN_DZD_RE.search(output)
        assert t(lang, "base_price_label") in output
        assert "$8.52" in output
        assert "$9.14" in output
        assert "-7%" in output
        # Coins falls back to REAL numeric base price + in-app coins note
        assert t(lang, "coins_price_label") in output
        assert t(lang, "coins_extra_in_app") in output
        # Unverified channel price rows are OMITTED completely (no placeholder filler!)
        assert t(lang, "super_deals_price_label") not in output
        assert t(lang, "welcome_deal_price_label") not in output
        assert t(lang, "bundle_price_label") not in output
        # No coupon UI anywhere
        assert "🎟️" not in output
        # Product evaluate_rate appears labeled as product positive rate, NOT store badge
        assert "96.4%" in output
        assert "Clean Tech Store (🟢" not in output
        assert "Clean Tech Store (🟡" not in output
        assert "Clean Tech Store (🔴" not in output
        _assert_valid_telegram_html(output)

    # 2. NO numeric price at all + empty enrichment:
    #    - ALL price rows (base, welcome, superdeals, coins, bundle) are OMITTED cleanly!
    no_price_bundle = _make_bundle(
        price=None,
        original_price=None,
        discount=None,
        enrichment=EnrichmentResult.empty(),
        algeria=AlgeriaInsights(),
    )
    for output in (
        format_photo_caption(no_price_bundle, lang=lang, use_custom_emoji=False),
        format_copyable_text(no_price_bundle, lang=lang, use_custom_emoji=False),
        format_photo_caption(no_price_bundle, lang=lang, use_custom_emoji=True),
    ):
        for forbidden in _BROKEN_PLACEHOLDER_PATTERNS:
            assert forbidden not in output
        assert t(lang, "base_price_label") not in output
        assert t(lang, "welcome_deal_price_label") not in output
        assert t(lang, "super_deals_price_label") not in output
        assert t(lang, "coins_price_label") not in output
        assert t(lang, "coins_discount_only_label") not in output
        assert t(lang, "bundle_price_label") not in output
        _assert_valid_telegram_html(output)


@pytest.mark.parametrize("lang", SUPPORTED_LANGUAGES)
def test_coins_line_variants(lang: str) -> None:
    # 1. Verified coins_price_usd + coins_discount_percent
    b_full = _make_bundle(
        price=8.52,
        enrichment=EnrichmentResult(coins_price_usd=3.63, coins_discount_percent=2.0),
    )
    for out in (
        format_photo_caption(b_full, lang=lang, use_custom_emoji=False),
        format_copyable_text(b_full, lang=lang, use_custom_emoji=False),
    ):
        assert t(lang, "coins_price_label") in out
        assert "$3.63" in out
        assert "-2%" in out
        assert t(lang, "coins_extra_in_app") not in out
        _assert_valid_telegram_html(out)

    # 2. Verified coins_discount_percent WITHOUT coins_price_usd
    b_pct_only = _make_bundle(
        price=8.52,
        enrichment=EnrichmentResult(coins_price_usd=None, coins_discount_percent=2.0),
    )
    for out in (
        format_photo_caption(b_pct_only, lang=lang, use_custom_emoji=False),
        format_copyable_text(b_pct_only, lang=lang, use_custom_emoji=False),
    ):
        assert t(lang, "coins_discount_only_label") in out
        assert "-2%" in out
        assert t(lang, "coins_extra_in_app") not in out
        _assert_valid_telegram_html(out)

    # 3. Verified coins_price_usd WITHOUT coins_discount_percent
    b_price_only = _make_bundle(
        price=8.52,
        enrichment=EnrichmentResult(coins_price_usd=7.90, coins_discount_percent=None),
    )
    out_price_only = format_photo_caption(b_price_only, lang=lang, use_custom_emoji=False)
    assert t(lang, "coins_price_label") in out_price_only
    assert "$7.90" in out_price_only
    assert t(lang, "coins_extra_in_app") not in out_price_only
    _assert_valid_telegram_html(out_price_only)


@pytest.mark.parametrize(
    ("lang", "expected_prefix"),
    (
        ("ar", "🎁 سعر الترحيب (حساب جديد): <b>"),
        ("dz", "🎁 سوم الترحيب (كونت جديد): <b>"),
        ("fr", "🎁 Offre de bienvenue : <b>"),
    ),
)
def test_welcome_deal_row_only_when_strictly_lower_than_base(
    lang: str, expected_prefix: str
) -> None:
    # Strictly lower -> shown in both caption and copyable
    b_lower = _make_bundle(
        price=8.52,
        enrichment=EnrichmentResult(welcome_deal_price_usd=4.02),
    )
    for out in (
        format_photo_caption(b_lower, lang=lang, use_custom_emoji=False),
        format_copyable_text(b_lower, lang=lang, use_custom_emoji=False),
    ):
        assert f"{expected_prefix}{usd(4.02)}</b>" in out
        _assert_valid_telegram_html(out)

    # Equal to base -> OMITTED
    b_equal = _make_bundle(
        price=8.52,
        enrichment=EnrichmentResult(welcome_deal_price_usd=8.52),
    )
    for out in (
        format_photo_caption(b_equal, lang=lang, use_custom_emoji=False),
        format_copyable_text(b_equal, lang=lang, use_custom_emoji=False),
    ):
        assert t(lang, "welcome_deal_price_label") not in out

    # Higher than base -> OMITTED
    b_higher = _make_bundle(
        price=8.52,
        enrichment=EnrichmentResult(welcome_deal_price_usd=9.99),
    )
    assert t(lang, "welcome_deal_price_label") not in format_photo_caption(
        b_higher, lang=lang, use_custom_emoji=False
    )

    # Missing base price -> OMITTED
    b_no_base = _make_bundle(
        price=None,
        original_price=None,
        enrichment=EnrichmentResult(welcome_deal_price_usd=4.02),
    )
    assert t(lang, "welcome_deal_price_label") not in format_photo_caption(
        b_no_base, lang=lang, use_custom_emoji=False
    )


@pytest.mark.parametrize("lang", SUPPORTED_LANGUAGES)
def test_super_deals_row_only_when_verified_numeric_price(lang: str) -> None:
    b_with = _make_bundle(
        price=150.0,
        enrichment=EnrichmentResult(super_deals_price_usd=135.70, is_super_deal=True),
    )
    for out in (
        format_photo_caption(b_with, lang=lang, use_custom_emoji=False),
        format_copyable_text(b_with, lang=lang, use_custom_emoji=False),
    ):
        assert t(lang, "super_deals_price_label") in out
        assert "$135.70" in out
        _assert_valid_telegram_html(out)

    b_without = _make_bundle(
        price=150.0,
        enrichment=EnrichmentResult(super_deals_price_usd=None, is_super_deal=False),
    )
    for out in (
        format_photo_caption(b_without, lang=lang, use_custom_emoji=False),
        format_copyable_text(b_without, lang=lang, use_custom_emoji=False),
    ):
        assert t(lang, "super_deals_price_label") not in out
        for forbidden in _BROKEN_PLACEHOLDER_PATTERNS:
            assert forbidden not in out
    # SuperDeals inline button and copyable URL remain available
    btns = _flatten_buttons(b_without, lang)
    assert any(b.url == "https://s.click.aliexpress.com/e/_super1" for b in btns)
    assert "https://s.click.aliexpress.com/e/_super1" in format_copyable_text(b_without, lang=lang)


@pytest.mark.parametrize("lang", SUPPORTED_LANGUAGES)
def test_choice_badge_with_shipping_variants(lang: str) -> None:
    # 1. Free shipping + Choice
    b_free = _make_bundle(
        enrichment=EnrichmentResult(is_choice=True),
        algeria=AlgeriaInsights(
            shipping_fee_usd=0.0,
            is_free_shipping=True,
            delivery_days_text="10-15",
        ),
    )
    for out in (
        format_photo_caption(b_free, lang=lang, use_custom_emoji=False),
        format_copyable_text(b_free, lang=lang, use_custom_emoji=False),
    ):
        assert f"🟢 {t(lang, 'shipping_free_dz')} (Choice ✨)" in out
        assert "10-15" in out
        _assert_valid_telegram_html(out)

    # 2. Paid shipping + Choice
    b_paid = _make_bundle(
        enrichment=EnrichmentResult(is_choice=True),
        algeria=AlgeriaInsights(shipping_fee_usd=2.50, is_free_shipping=False),
    )
    out_paid = format_photo_caption(b_paid, lang=lang, use_custom_emoji=False)
    assert "$2.50" in out_paid
    assert "(Choice ✨)" in out_paid

    # 3. Choice with no shipping fee/days
    b_only_choice = _make_bundle(
        enrichment=EnrichmentResult(is_choice=True),
        algeria=AlgeriaInsights(),
    )
    assert "✨ Choice" in format_photo_caption(b_only_choice, lang=lang, use_custom_emoji=False)

    # 4. Non-Choice -> no Choice badge
    b_not_choice = _make_bundle(
        enrichment=EnrichmentResult(is_choice=False),
        algeria=AlgeriaInsights(shipping_fee_usd=0.0, is_free_shipping=True),
    )
    assert "Choice" not in format_photo_caption(b_not_choice, lang=lang, use_custom_emoji=False)


def test_enrichment_rating_sales_and_store_fallbacks() -> None:
    bundle = _make_bundle(
        evaluate_rate=None,
        lastest_volume=None,
        shop_name=None,
        sku_detail=None,
        enrichment=EnrichmentResult(
            product_score=4.8,
            review_count=53,
            sales_count=663,
            store_name="Nothing Flagship Store",
            store_positive_rate=96.5,
            source="rapidapi_datahub",
        ),
    )
    for out in (
        format_photo_caption(bundle, lang="ar", use_custom_emoji=False),
        format_copyable_text(bundle, lang="ar", use_custom_emoji=False),
    ):
        assert "4.8/5" in out
        assert "53" in out
        assert "663+" in out
        assert "Nothing Flagship Store" in out
        assert "🟢" in out
        assert "96.5%" in out
        _assert_valid_telegram_html(out)


def test_store_trust_color_tiers_only_when_verified() -> None:
    for rate, expected_emoji in ((98.7, "🟢"), (92.0, "🟡"), (85.0, "🔴")):
        bundle = _make_bundle(
            shop_name="Verified Shop",
            enrichment=EnrichmentResult(store_positive_rate=rate, source="tier1"),
        )
        caption = format_photo_caption(bundle, lang="ar", use_custom_emoji=False)
        assert expected_emoji in caption
        assert f"{rate:.1f}%" in caption or f"{int(rate)}%" in caption


def test_verified_super_deals_coins_and_bundle_rows_rendered_cleanly() -> None:
    bundle = _make_bundle(
        price=100.0,
        enrichment=EnrichmentResult(
            welcome_deal_price_usd=72.0,
            super_deals_price_usd=89.0,
            coins_discount_percent=15.0,
            coins_price_usd=85.0,
            is_bundle_deal=True,
            bundle_price_usd=79.50,
            is_choice=True,
            store_positive_rate=97.2,
            source="third_party",
        ),
        algeria=AlgeriaInsights(shipping_fee_usd=0.0, is_free_shipping=True),
    )
    caption = format_photo_caption(bundle, lang="fr", use_custom_emoji=False)
    assert "$100.00" in caption
    assert "$72.00" in caption
    assert "$89.00" in caption
    assert "$85.00" in caption
    assert "-15%" in caption
    assert "$79.50" in caption
    assert "(Choice ✨)" in caption
    assert "🟢" in caption
    assert "97.2%" in caption
    assert "🎟️" not in caption
    _assert_valid_telegram_html(caption)


# ---------------------------------------------------------------------------
# Bundle Deals Button & Copyable Text Rules (True / None / False)
# ---------------------------------------------------------------------------


def _flatten_buttons(bundle: EnrichedProductBundle, lang: str = "ar"):
    kb = build_deal_keyboard(bundle, lang=lang)
    return [btn for row in kb.inline_keyboard for btn in row]


def test_bundle_rules_true_none_false() -> None:
    # 1. is_bundle_deal=True + verified price -> highlighted button + verified bundle price + link
    b_true = _make_bundle(
        enrichment=EnrichmentResult(is_bundle_deal=True, bundle_price_usd=19.99),
    )
    btns_true = _flatten_buttons(b_true, "ar")
    bundle_btns_true = [b for b in btns_true if b.url == "https://s.click.aliexpress.com/e/_bundle1"]
    assert len(bundle_btns_true) == 1
    assert "✨" in bundle_btns_true[0].text
    caption_true = format_photo_caption(b_true, "ar", use_custom_emoji=False)
    copyable_true = format_copyable_text(b_true, "ar", use_custom_emoji=False)
    assert "$19.99" in caption_true
    assert t("ar", "bundle_price_label") in caption_true
    assert "$19.99" in copyable_true
    assert "https://s.click.aliexpress.com/e/_bundle1" in copyable_true

    # 2. is_bundle_deal=True WITHOUT verified price -> button kept, text price line OMITTED
    b_true_no_price = _make_bundle(
        enrichment=EnrichmentResult(is_bundle_deal=True, bundle_price_usd=None),
    )
    assert t("ar", "bundle_price_label") not in format_photo_caption(
        b_true_no_price, "ar", use_custom_emoji=False
    )
    assert t("ar", "bundle_price_label") not in format_copyable_text(
        b_true_no_price, "ar", use_custom_emoji=False
    )

    # 3. is_bundle_deal=None -> button included with 3+ label, text price line OMITTED (no filler!)
    b_none = _make_bundle(
        enrichment=EnrichmentResult(is_bundle_deal=None, bundle_price_usd=None),
    )
    btns_none = _flatten_buttons(b_none, "fr")
    bundle_btns_none = [b for b in btns_none if b.url == "https://s.click.aliexpress.com/e/_bundle1"]
    assert len(bundle_btns_none) == 1
    assert "3+" in bundle_btns_none[0].text
    caption_none = format_photo_caption(b_none, "fr", use_custom_emoji=False)
    copyable_none = format_copyable_text(b_none, "fr", use_custom_emoji=False)
    assert t("fr", "bundle_price_label") not in caption_none
    assert t("fr", "bundle_price_label") not in copyable_none
    for forbidden in _BROKEN_PLACEHOLDER_PATTERNS:
        assert forbidden not in caption_none
        assert forbidden not in copyable_none
    assert "https://s.click.aliexpress.com/e/_bundle1" in copyable_none

    # 4. is_bundle_deal=False -> button EXCLUDED + omitted from copyable + text price line OMITTED
    b_false = _make_bundle(
        enrichment=EnrichmentResult(is_bundle_deal=False, bundle_price_usd=15.0),
    )
    btns_false = _flatten_buttons(b_false, "dz")
    bundle_btns_false = [
        b for b in btns_false if b.url == "https://s.click.aliexpress.com/e/_bundle1"
    ]
    assert bundle_btns_false == []
    caption_false = format_photo_caption(b_false, "dz", use_custom_emoji=False)
    copyable_false = format_copyable_text(b_false, "dz", use_custom_emoji=False)
    assert t("dz", "bundle_price_label") not in caption_false
    assert t("dz", "bundle_price_label") not in copyable_false
    for forbidden in _BROKEN_PLACEHOLDER_PATTERNS:
        assert forbidden not in caption_false
        assert forbidden not in copyable_false
    assert "https://s.click.aliexpress.com/e/_bundle1" not in copyable_false


def test_keyboard_rows_and_callback_data_without_coupons() -> None:
    bundle = _make_bundle(enrichment=EnrichmentResult(is_bundle_deal=None))
    kb = build_deal_keyboard(bundle, lang="ar")
    assert len(kb.inline_keyboard) == 4
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
    assert callbacks == [
        f"copy:{bundle.product_id}",
        f"langmenu:{bundle.product_id}",
    ]
    assert all(not (cb or "").startswith("coupons:") for cb in callbacks)

    lang_kb = build_language_keyboard(product_id=bundle.product_id, lang="ar")
    lang_cbs = [b.callback_data for row in lang_kb.inline_keyboard for b in row]
    assert lang_cbs == [
        f"setlang:ar:{bundle.product_id}",
        f"setlang:dz:{bundle.product_id}",
        f"setlang:fr:{bundle.product_id}",
    ]


# ---------------------------------------------------------------------------
# Algeria Shipping, Customs & Restricted Alerts (No Coupons)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lang", SUPPORTED_LANGUAGES)
def test_algeria_alerts_and_shipping_end_to_end(lang: str) -> None:
    settings = _make_settings()
    product = ProductDetail(
        product_id="1005008888888888",
        product_title="FPV Quadcopter Drone 4K Camera Pro",
        target_sale_price=360.0,
    )
    shipping = ShippingInfo(shipping_fee=25.0, min_delivery_days=14, max_delivery_days=22)
    insights = analyze_algeria_insights(
        product=product,
        sku_detail=None,
        shipping=shipping,
        promotions=[],
        admin_coupons=[],
        settings=settings,
    )
    assert insights.customs_warning is True
    assert insights.is_high_shipping_trap is True
    assert "drone" in insights.restricted_keywords_matched

    bundle = EnrichedProductBundle(
        product_id=product.product_id,
        product=product,
        links=AffiliateLinks(
            direct="https://www.aliexpress.com/item/1005008888888888.html",
            coins_direct="https://www.aliexpress.com/item/1005008888888888.html?sourceType=620",
            coins_hub="https://m.aliexpress.com/p/coin-index/index.html?productIds=1005008888888888",
            bundle_deals=None,
            super_deals="https://www.aliexpress.com/item/1005008888888888.html?sourceType=562",
            is_monetized=False,
        ),
        algeria=insights,
    )
    caption = format_photo_caption(bundle, lang=lang, use_custom_emoji=False)
    assert "$25.00" in caption
    assert t(lang, "shipping_trap_badge") in caption
    assert "14-22" in caption
    assert "$350+" in caption
    assert "drone" in caption
    assert "🎟️" not in caption
    assert t(lang, "non_monetized_notice") in caption
    assert not _FORBIDDEN_DZD_RE.search(caption)
    _assert_valid_telegram_html(caption)


def test_free_shipping_badge_rendered() -> None:
    bundle = _make_bundle(
        algeria=AlgeriaInsights(
            shipping_fee_usd=0.0,
            is_free_shipping=True,
            delivery_days_text="10-15",
        )
    )
    for lang in SUPPORTED_LANGUAGES:
        caption = format_photo_caption(bundle, lang=lang, use_custom_emoji=False)
        assert f"🟢 {t(lang, 'shipping_free_dz')}" in caption
        assert "10-15" in caption


def test_copyable_text_contains_raw_links_and_deal_prices_without_coupons() -> None:
    bundle = _make_bundle(
        price=49.99,
        algeria=AlgeriaInsights(
            shipping_fee_usd=0.0,
            is_free_shipping=True,
            matched_coupons=[CouponRecord(code="DZ08", discount_usd=8.0, min_spend_usd=49.0)],
        ),
        enrichment=EnrichmentResult(
            welcome_deal_price_usd=35.00,
            super_deals_price_usd=44.50,
            coins_price_usd=41.00,
            is_bundle_deal=True,
            bundle_price_usd=39.00,
            is_choice=True,
            store_positive_rate=96.5,
        ),
    )
    text = format_copyable_text(bundle, lang="ar", use_custom_emoji=False)
    assert "https://s.click.aliexpress.com/e/_coins1" in text
    assert "https://s.click.aliexpress.com/e/_coinshub1" in text
    assert "https://s.click.aliexpress.com/e/_bundle1" in text
    assert "https://s.click.aliexpress.com/e/_super1" in text
    assert "https://s.click.aliexpress.com/e/_direct1" in text
    assert "$49.99" in text
    assert "$35.00" in text
    assert "$44.50" in text
    assert "$41.00" in text
    assert "$39.00" in text
    assert "(Choice ✨)" in text
    assert "<a href=" not in text
    assert "DZ08" not in text
    assert "🎟️" not in text
    assert "96.5%" in text
    for forbidden in _BROKEN_PLACEHOLDER_PATTERNS:
        assert forbidden not in text
    _assert_valid_telegram_html(text)


# ---------------------------------------------------------------------------
# Telegram Premium Custom Emoji Theme (ZEROX_660_by_TgEmodziBot)
# ---------------------------------------------------------------------------


def test_custom_emoji_theme_renders_tags_button_icons_and_styles() -> None:
    assert EMOJI_PACK_NAME == "ZEROX_660_by_TgEmodziBot"
    assert replace_leading_emoji("🔥 <b>HOT</b>", "hot", enabled=True).startswith(
        f'<tg-emoji emoji-id="{CUSTOM_EMOJIS["hot"].custom_id}">🔥'
    )
    assert "<b>HOT</b>" in replace_leading_emoji("🔥 <b>HOT</b>", "hot", enabled=True)
    assert strip_button_leading_emoji("🪙 تخفيض العملات") == "تخفيض العملات"

    bundle = _make_bundle(
        price=100.0,
        original_price=140.0,
        discount="29%",
        enrichment=EnrichmentResult(
            welcome_deal_price_usd=75.0,
            super_deals_price_usd=92.0,
            coins_price_usd=88.0,
            coins_discount_percent=12.0,
            is_bundle_deal=True,
            bundle_price_usd=84.0,
            is_choice=True,
            store_positive_rate=98.2,
        ),
        algeria=AlgeriaInsights(
            shipping_fee_usd=0.0,
            is_free_shipping=True,
            delivery_days_text="10-15",
        ),
    )

    caption = format_photo_caption(bundle, lang="ar", use_custom_emoji=True)
    copyable = format_copyable_text(bundle, lang="ar", use_custom_emoji=True)
    for out in (caption, copyable):
        for slot in (
            "product",
            "price",
            "fire",
            "welcome_deal",
            "super_deals",
            "coins",
            "bundle",
            "free_shipping",
            "choice",
            "delivery",
            "rating",
            "sales",
            "store",
            "store_verified",
        ):
            assert ce(slot, enabled=True) in out
        _assert_valid_telegram_html(out)
    assert telegram_text_length(caption) <= MAX_CAPTION_LENGTH

    # Colored buttons with icon_custom_emoji_id and NO duplicate leading standard emoji
    kb = build_deal_keyboard(bundle, lang="ar", use_custom_emoji=True)
    btns = [b for row in kb.inline_keyboard for b in row]
    by_text = {b.text: b for b in btns}
    assert "تخفيض العملات" in by_text
    assert by_text["تخفيض العملات"].icon_custom_emoji_id == emoji_id("coins")
    assert by_text["تخفيض العملات"].style == "success"
    assert by_text["صفحة العملات"].icon_custom_emoji_id == emoji_id("fire")
    assert by_text["صفحة العملات"].style == "danger"
    assert by_text["عروض الباندل ✨"].icon_custom_emoji_id == emoji_id("bundle")
    assert by_text["عروض الباندل ✨"].style == "primary"
    assert by_text["سوبر ديلز"].icon_custom_emoji_id == emoji_id("super_deals")
    assert by_text["سوبر ديلز"].style == "primary"
    assert by_text["الرابط المباشر"].icon_custom_emoji_id == emoji_id("direct_link")
    assert by_text["نص قابل للنسخ"].icon_custom_emoji_id == emoji_id("copy")
    assert by_text["AR/دارجة/FR"].icon_custom_emoji_id == emoji_id("lang")

    # Plain mode omits icon_custom_emoji_id and style, keeping standard emojis
    plain_kb = build_deal_keyboard(bundle, lang="ar", use_custom_emoji=False)
    plain_btns = [b for row in plain_kb.inline_keyboard for b in row]
    assert all(b.icon_custom_emoji_id is None for b in plain_btns)
    assert all(b.style is None for b in plain_btns)
    assert any(b.text.startswith("🪙") for b in plain_btns)


def test_format_hot_deals_message() -> None:
    assert format_hot_deals([], lang="ar") == t("ar", "no_hot_deals")

    products = [
        ProductDetail(
            product_id="1005001111111111",
            product_title="Baseus 65W GaN Charger & Cable",
            target_sale_price=24.5,
            target_original_price=49.0,
            lastest_volume=3200,
            promotion_link="https://s.click.aliexpress.com/e/_hot1",
        )
    ]
    hot_text = format_hot_deals(products, lang="dz", keywords="charger")
    assert "charger" in hot_text
    assert "$24.50" in hot_text
    assert "Baseus 65W GaN Charger &amp; Cable" in hot_text
    assert "https://s.click.aliexpress.com/e/_hot1" in hot_text
    assert not _FORBIDDEN_DZD_RE.search(hot_text)
    _assert_valid_telegram_html(hot_text)


# ---------------------------------------------------------------------------
# Secret Redaction Verification
# ---------------------------------------------------------------------------


def test_secret_redaction_masks_tokens_secrets_and_signatures() -> None:
    fake_bot_token = "123456789:AAFakeTokenSecret123456789_abc"
    fake_app_secret = "SUPER_SECRET_ALIEXPRESS_APP_KEY_XYZ"
    fake_sign = "ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789"

    redactor = SecretRedactingFilter([fake_bot_token, fake_app_secret])
    record = logging.LogRecord(
        name="ae_bot.test",
        level=logging.ERROR,
        pathname="test.py",
        lineno=1,
        msg="Failed calling https://api.telegram.org/bot%s/sendPhoto app_secret=%s sign=%s",
        args=(fake_bot_token, fake_app_secret, fake_sign),
        exc_info=None,
    )
    assert redactor.filter(record) is True
    rendered = record.getMessage()
    assert fake_bot_token not in rendered
    assert fake_app_secret not in rendered
    assert fake_sign not in rendered
    assert "***REDACTED***" in rendered
