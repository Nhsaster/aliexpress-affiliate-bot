from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from ae_bot.aliexpress.client import AliExpressAPIError
from ae_bot.aliexpress.models import (
    CouponRecord,
    EnrichmentResult,
    GeneratedLink,
    ProductDetail,
    PromoCodeInfo,
    PromotionItem,
    ShippingInfo,
    SkuDetailResponse,
    SkuInfo,
)
from ae_bot.config import Settings
from ae_bot.services.algeria_rules import analyze_algeria_insights
from ae_bot.services.deal_service import DealService, map_api_language
from ae_bot.storage.database import Database


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "telegram_bot_token": SecretStr("123456:FAKE_TEST_BOT_TOKEN"),
        "aliexpress_app_key": "FAKE_APP_KEY",
        "aliexpress_app_secret": SecretStr("FAKE_APP_SECRET"),
        "aliexpress_tracking_id": "dz_default_track",
        "default_country": "DZ",
        "default_currency": "USD",
        "customs_warning_usd": 350.0,
        "high_shipping_warning_usd": 10.0,
        "enable_web_enrichment": False,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


@pytest.fixture
async def db() -> Database:
    database = Database(":memory:")
    await database.init()
    yield database
    await database.close()


# ---- Algeria Rules Tests (Strictly USD Only) ----


def test_algeria_rules_free_shipping_and_sku_fallback() -> None:
    settings = _make_settings()
    product = ProductDetail(
        product_id="100500111",
        product_title="Wireless Mechanical Keyboard RGB",
        target_sale_price=45.0,
    )
    sku_detail = SkuDetailResponse(
        product_id="100500111",
        skus=[
            SkuInfo(sku_id="s1", shipping_fees=5.50, min_delivery_days=15, max_delivery_days=25),
            SkuInfo(
                sku_id="s2",
                shipping_fees=0.0,
                ship_from_country="CN",
                min_delivery_days=12,
                max_delivery_days=18,
            ),
        ],
    )

    insights = analyze_algeria_insights(
        product=product,
        sku_detail=sku_detail,
        shipping=None,
        promotions=[],
        admin_coupons=[],
        settings=settings,
    )
    assert insights.shipping_fee_usd == 0.0
    assert insights.is_free_shipping is True
    assert insights.is_high_shipping_trap is False
    assert insights.delivery_days_text == "12-18"
    assert insights.ship_from_country == "CN"
    assert insights.customs_warning is False
    assert insights.restricted_keywords_matched == []


def test_algeria_rules_shipping_trap_and_customs_warning() -> None:
    settings = _make_settings(customs_warning_usd=350.0, high_shipping_warning_usd=10.0)

    # Trap via ratio: $10 item with $4 shipping (40% >= 35%)
    cheap_product = ProductDetail(
        product_id="100500222",
        product_title="Phone Case Silicone",
        target_sale_price=10.0,
    )
    ratio_insights = analyze_algeria_insights(
        product=cheap_product,
        sku_detail=None,
        shipping=ShippingInfo(shipping_fee=4.0, delivery_days="20-30", ship_from_country="CN"),
        promotions=[],
        admin_coupons=[],
        settings=settings,
    )
    assert ratio_insights.is_free_shipping is False
    assert ratio_insights.is_high_shipping_trap is True
    assert ratio_insights.customs_warning is False

    # Trap via flat fee >= $10 AND customs warning via combined total ($345 + $12 = $357 >= $350)
    expensive_product = ProductDetail(
        product_id="100500333",
        product_title="Mini PC Intel N100 16GB RAM",
        target_sale_price=345.0,
    )
    customs_insights = analyze_algeria_insights(
        product=expensive_product,
        sku_detail=None,
        shipping=ShippingInfo(shipping_fee=12.0, min_delivery_days=14, max_delivery_days=22),
        promotions=[],
        admin_coupons=[],
        settings=settings,
    )
    assert customs_insights.is_high_shipping_trap is True
    assert customs_insights.customs_warning is True
    assert customs_insights.delivery_days_text == "14-22"


@pytest.mark.parametrize(
    ("title", "category", "expected_keyword"),
    [
        ("4K Mini FPV Drone Brushless Quadcopter", "Toys", "drone"),
        ("طائرة درون احترافية للتصوير", "إلكترونيات", "درون"),
        ("Baofeng UV-5R Dual Band Walkie-Talkie Transceiver", "Comms", "baofeng"),
        ("جهاز اتصال لاسلكي بعيد المدى", "اتصالات", "جهاز لاسلكي"),
        ("Mini Spy Camera Hidden Camera 1080P WiFi", "Security", "spy camera"),
        ("كاميرا مخفية صغيرة واي فاي", "أمن", "كاميرا مخفية"),
        ("Car GPS Tracker Real Time GSM", "Auto", "gps tracker"),
        ("جهاز تتبع للسيارات صغير", "سيارات", "جهاز تتبع"),
        ("Smart Camera Glasses HD Recording", "Gadgets", "camera glasses"),
        ("نظارات بكاميرا للتصوير", "إكسسوارات", "نظارات بكاميرا"),
    ],
)
def test_algeria_rules_restricted_keywords_detected(
    title: str,
    category: str,
    expected_keyword: str,
) -> None:
    settings = _make_settings()
    product = ProductDetail(
        product_id="100500444",
        product_title=title,
        first_level_category_name=category,
        target_sale_price=25.0,
    )
    insights = analyze_algeria_insights(
        product=product,
        sku_detail=None,
        shipping=None,
        promotions=[],
        admin_coupons=[],
        settings=settings,
    )
    assert expected_keyword in insights.restricted_keywords_matched


def test_algeria_rules_avoids_false_positive_restricted_matches() -> None:
    settings = _make_settings()
    product = ProductDetail(
        product_id="100500445",
        product_title="شاحن لاسلكي سريع للهاتف مع سماعات بلوتوث بدون أسلاك",
        first_level_category_name="Phone Accessories",
        target_sale_price=15.0,
    )
    insights = analyze_algeria_insights(
        product=product,
        sku_detail=None,
        shipping=None,
        promotions=[],
        admin_coupons=[],
        settings=settings,
    )
    assert insights.restricted_keywords_matched == []

    # General wireless electronics (Wi-Fi/Bluetooth/ESP32/mouse) should also NOT trigger walkie-talkie warning
    wireless_board = ProductDetail(
        product_id="100500446",
        product_title="ESP32-S3 واي فاي بلوتوث وحدة لاسلكية ماوس لاسلكي",
        first_level_category_name="Electronic Components",
        target_sale_price=6.0,
    )
    board_insights = analyze_algeria_insights(
        product=wireless_board,
        sku_detail=None,
        shipping=None,
        promotions=[],
        admin_coupons=[],
        settings=settings,
    )
    assert board_insights.restricted_keywords_matched == []


def test_algeria_rules_coupon_combining_dedup_near_threshold_and_sorting() -> None:
    settings = _make_settings()
    product = ProductDetail(
        product_id="100500555",
        product_title="Gaming Mouse Wireless",
        target_sale_price=45.0,
        promo_code_info=PromoCodeInfo(
            promo_code="AEPRO5",
            code_value="$5.00",
            code_mini_spend="$30.00",
        ),
    )
    promotions = [
        PromotionItem(
            offer_type="COUPON",
            generic_redemption_code="DZVIP8",
            money_off_amount=8.0,
            minimum_purchase_amount=40.0,
            long_title="$8 off $40",
        ),
        # Duplicate code with lower discount should be deduped in favor of AEPRO5 ($5)
        PromotionItem(
            offer_type="COUPON",
            generic_redemption_code="aepro5",
            money_off_amount=3.0,
            minimum_purchase_amount=30.0,
        ),
    ]
    admin_coupons = [
        CouponRecord(code="DZ3", discount_usd=3.0, min_spend_usd=29.0, label="DZ Choice"),
        CouponRecord(code="DZ20", discount_usd=20.0, min_spend_usd=150.0, label="Too high"),
        CouponRecord(code="OFF99", discount_usd=99.0, min_spend_usd=10.0, active=False),
    ]

    insights = analyze_algeria_insights(
        product=product,
        sku_detail=None,
        shipping=None,
        promotions=promotions,
        admin_coupons=admin_coupons,
        settings=settings,
    )
    assert [c.code for c in insights.matched_coupons] == ["DZVIP8", "AEPRO5", "DZ3"]
    assert [c.discount_usd for c in insights.matched_coupons] == [8.0, 5.0, 3.0]

    # Near-threshold fallback (within 15%): $26 product vs $30 coupon (30 * 0.85 = 25.5)
    near_product = ProductDetail(
        product_id="100500556",
        product_title="USB-C Hub",
        target_sale_price=26.0,
    )
    near_insights = analyze_algeria_insights(
        product=near_product,
        sku_detail=None,
        shipping=None,
        promotions=[],
        admin_coupons=[
            CouponRecord(code="NEAR4", discount_usd=4.0, min_spend_usd=30.0),
            CouponRecord(code="FAR15", discount_usd=15.0, min_spend_usd=100.0),
        ],
        settings=settings,
    )
    assert [c.code for c in near_insights.matched_coupons] == ["NEAR4"]


# ---- DealService Tests ----


def test_language_mapping() -> None:
    assert map_api_language("ar") == "AR"
    assert map_api_language("dz") == "AR"
    assert map_api_language("fr") == "FR"
    assert map_api_language("unknown") == "AR"


async def test_deal_service_build_deal_happy_path_and_caching(db: Database) -> None:
    settings = _make_settings()
    product_id = "1005006123456789"
    await db.set_setting("tracking_id", "custom_dz_track")
    await db.replace_coupons(
        [CouponRecord(code="DZ4", discount_usd=4.0, min_spend_usd=25.0, label="Algeria $4")]
    )

    raw_direct = settings.direct_url_template.format(product_id=product_id)
    raw_coins_direct = settings.coins_direct_url_template.format(product_id=product_id)
    raw_coins_hub = settings.coins_hub_url_template.format(product_id=product_id)
    raw_bundle = settings.bundle_deals_url_template.format(product_id=product_id)
    raw_super = settings.super_deals_url_template.format(product_id=product_id)

    api_client = AsyncMock()
    api_client.get_product_detail.return_value = [
        ProductDetail(
            product_id=product_id,
            sku_id="120000123",
            product_title="ANC Wireless Earbuds",
            product_main_image_url="https://ae01.alicdn.com/kf/img.jpg",
            target_sale_price=30.0,
            target_original_price=60.0,
            lastest_volume=1200,
            evaluate_rate="96.5%",
            shop_name="Audio Official Store",
        )
    ]
    api_client.generate_affiliate_links.return_value = {
        raw_direct: GeneratedLink(source_value=raw_direct, promotion_link="https://s.click.aliexpress.com/e/dir"),
        raw_coins_direct: GeneratedLink(source_value=raw_coins_direct, promotion_link="https://s.click.aliexpress.com/e/cdir"),
        raw_coins_hub: GeneratedLink(source_value=raw_coins_hub, promotion_link="https://s.click.aliexpress.com/e/chub"),
        raw_bundle: GeneratedLink(source_value=raw_bundle, promotion_link="https://s.click.aliexpress.com/e/bnd"),
        raw_super: GeneratedLink(source_value=raw_super, promotion_link="https://s.click.aliexpress.com/e/sup"),
    }
    api_client.get_product_sku_detail.return_value = SkuDetailResponse(
        product_id=product_id,
        product_score=4.8,
        review_number=310,
        skus=[SkuInfo(sku_id="120000123", shipping_fees=None)],
    )
    api_client.get_promotion_info.return_value = []
    api_client.get_product_shipping.return_value = ShippingInfo(
        shipping_fee=0.0,
        ship_from_country="CN",
        min_delivery_days=10,
        max_delivery_days=16,
    )

    enricher = AsyncMock()
    enricher.enrich.return_value = EnrichmentResult(
        coins_discount_percent=10.0,
        coins_price_usd=None,
        is_bundle_deal=True,
        bundle_price_usd=24.5,
        store_positive_rate=98.2,
        source="direct_public",
    )

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(product_id, lang="dz")

    assert bundle is not None
    assert bundle.from_cache is False
    assert bundle.links.is_monetized is True
    assert bundle.links.coins_direct == "https://s.click.aliexpress.com/e/cdir"
    assert bundle.enrichment.coins_price_usd == 27.0  # 30.0 * (1 - 10%)
    assert bundle.algeria.is_free_shipping is True
    assert bundle.algeria.delivery_days_text == "10-16"
    assert bundle.algeria.matched_coupons == []
    assert bundle.similar_products == []

    # Confirm runtime tracking ID and AR language mapping were sent
    api_client.get_product_detail.assert_awaited_once_with(
        [product_id],
        tracking_id="custom_dz_track",
        country="DZ",
        target_currency="USD",
        target_language="AR",
    )
    api_client.get_product_shipping.assert_awaited_once()
    api_client.smart_match_products.assert_not_awaited()

    # Second call hits SQLite cache
    cached_bundle = await service.build_deal(product_id, lang="dz")
    assert cached_bundle is not None
    assert cached_bundle.from_cache is True
    assert api_client.get_product_detail.await_count == 1

    # force_refresh=True bypasses cache
    refreshed_bundle = await service.build_deal(product_id, lang="dz", force_refresh=True)
    assert refreshed_bundle is not None
    assert refreshed_bundle.from_cache is False
    assert api_client.get_product_detail.await_count == 2


async def test_deal_service_non_monetized_fallback_and_smart_match(db: Database) -> None:
    settings = _make_settings()
    product_id = "1005009998887776"

    api_client = AsyncMock()
    api_client.get_product_detail.return_value = [
        ProductDetail(
            product_id=product_id,
            sku_id="sku1",
            product_title="Non-Affiliate Specialty Item",
            target_sale_price=22.0,
        )
    ]
    api_client.generate_affiliate_links.return_value = {}
    api_client.get_product_sku_detail.return_value = SkuDetailResponse(
        product_id=product_id,
        skus=[SkuInfo(sku_id="sku1", shipping_fees=2.0)],
    )
    api_client.get_promotion_info.return_value = []
    api_client.smart_match_products.return_value = [
        ProductDetail(product_id="1005001", product_title="Alt 1", target_sale_price=19.0),
        ProductDetail(product_id="1005002", product_title="Alt 2", target_sale_price=20.0),
        ProductDetail(product_id="1005003", product_title="Alt 3", target_sale_price=21.0),
        ProductDetail(product_id="1005004", product_title="Alt 4", target_sale_price=23.0),
    ]

    enricher = AsyncMock()
    enricher.enrich.return_value = EnrichmentResult.empty()

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(product_id, lang="fr")

    assert bundle is not None
    assert bundle.links.is_monetized is False
    assert bundle.links.direct == settings.direct_url_template.format(product_id=product_id)
    assert bundle.links.coins_direct == settings.coins_direct_url_template.format(
        product_id=product_id
    )
    assert len(bundle.similar_products) == 3
    assert [p.product_id for p in bundle.similar_products] == ["1005001", "1005002", "1005003"]
    # Shipping API should NOT be called when SKU already supplied shipping_fees
    api_client.get_product_shipping.assert_not_awaited()
    api_client.smart_match_products.assert_awaited_once_with(
        product_id=product_id,
        tracking_id="dz_default_track",
        country="DZ",
        target_currency="USD",
        target_language="FR",
    )


async def test_deal_service_sku_fallback_and_graceful_errors(db: Database) -> None:
    settings = _make_settings()
    product_id = "1005003216549870"

    api_client = AsyncMock()
    api_client.get_product_detail.side_effect = AliExpressAPIError(
        message="Temporary failure", code="500"
    )
    api_client.generate_affiliate_links.return_value = {}
    api_client.get_product_sku_detail.return_value = SkuDetailResponse(
        product_id=product_id,
        title="Fallback Power Bank 20000mAh",
        image_link="https://ae01.alicdn.com/kf/pb.jpg",
        store_name="Power Store",
        order_number=450,
        skus=[
            SkuInfo(
                sku_id="sk_pb",
                price_with_tax=35.0,
                sale_price_with_tax=25.0,
                shipping_fees=None,
            )
        ],
    )
    api_client.get_promotion_info.side_effect = AliExpressAPIError(
        message="No API permission", code="15"
    )
    api_client.get_product_shipping.side_effect = AliExpressAPIError(
        message="No shipping permission", code="15"
    )
    api_client.smart_match_products.return_value = []

    enricher = AsyncMock()
    enricher.enrich.side_effect = RuntimeError("Enricher crashed")

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(product_id, lang="ar")

    assert bundle is not None
    assert bundle.product.product_title == "Fallback Power Bank 20000mAh"
    assert bundle.product.effective_price_usd == 25.0
    assert bundle.product.lastest_volume == 450
    assert bundle.shipping is None
    assert bundle.enrichment == EnrichmentResult.empty()

    # When both productdetail and sku_detail fail, build_deal returns None
    api_client.get_product_sku_detail.return_value = None
    assert await service.build_deal("1005000000000000", lang="ar") is None


async def test_deal_service_get_hot_deals(db: Database) -> None:
    settings = _make_settings()
    api_client = AsyncMock()
    api_client.query_hot_products.return_value = [
        ProductDetail(product_id=str(i), product_title=f"Hot {i}", target_sale_price=10.0 + i)
        for i in range(6)
    ]
    enricher = AsyncMock()

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    deals = await service.get_hot_deals(keywords="earbuds", lang="fr", limit=3)

    assert len(deals) == 3
    api_client.query_hot_products.assert_awaited_once_with(
        keywords="earbuds",
        tracking_id="dz_default_track",
        ship_to_country="DZ",
        target_currency="USD",
        target_language="FR",
        page_size=3,
    )


async def test_deal_service_non_affiliate_public_preview_and_partial_monetization(
    db: Database,
) -> None:
    """Any real AliExpress product (even if absent from productdetail.get) should still work."""
    settings = _make_settings()
    product_id = "1005009992121125"
    raw_direct = settings.direct_url_template.format(product_id=product_id)
    raw_coins_direct = settings.coins_direct_url_template.format(product_id=product_id)
    raw_coins_hub = settings.coins_hub_url_template.format(product_id=product_id)
    raw_bundle = settings.bundle_deals_url_template.format(product_id=product_id)
    raw_super = settings.super_deals_url_template.format(product_id=product_id)

    api_client = AsyncMock()
    # Both DZ and global productdetail.get return empty (non-affiliate item)
    api_client.get_product_detail.return_value = []
    # AliExpress still monetizes Coins Hub and Bundle Deals while leaving direct/coins/super empty
    api_client.generate_affiliate_links.return_value = {
        raw_direct: GeneratedLink(source_value=raw_direct, promotion_link=None),
        raw_coins_direct: GeneratedLink(source_value=raw_coins_direct, promotion_link=None),
        raw_coins_hub: GeneratedLink(
            source_value=raw_coins_hub, promotion_link="https://s.click.aliexpress.com/e/hub99"
        ),
        raw_bundle: GeneratedLink(
            source_value=raw_bundle, promotion_link="https://s.click.aliexpress.com/e/bnd99"
        ),
        raw_super: GeneratedLink(source_value=raw_super, promotion_link=None),
    }
    api_client.get_product_sku_detail.side_effect = AliExpressAPIError(
        message="No permission", code="InsufficientPermission"
    )
    api_client.get_promotion_info.side_effect = AliExpressAPIError(
        message="No permission", code="InsufficientPermission"
    )

    enricher = AsyncMock()
    enricher.enrich.return_value = EnrichmentResult.empty()
    enricher.fetch_public_product_preview.return_value = ProductDetail(
        product_id=product_id,
        product_title="ESP32-S3 DevKitC-1 Wi-Fi BLE 5.0",
        product_main_image_url="https://ae-pic-a1.aliexpress-media.com/kf/esp32.jpg",
        product_detail_url=raw_direct,
    )

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(product_id, lang="ar")

    assert bundle is not None
    assert bundle.product.product_title == "ESP32-S3 DevKitC-1 Wi-Fi BLE 5.0"
    assert bundle.product.product_main_image_url == "https://ae-pic-a1.aliexpress-media.com/kf/esp32.jpg"
    # Partial monetization preserves monetized s.click links AND falls back unmonetized buttons to raw URLs
    assert bundle.links.is_monetized is True
    assert bundle.links.coins_hub == "https://s.click.aliexpress.com/e/hub99"
    assert bundle.links.bundle_deals == "https://s.click.aliexpress.com/e/bnd99"
    assert bundle.links.direct == raw_direct
    assert bundle.links.coins_direct == raw_coins_direct
    assert bundle.links.super_deals == raw_super
    # Confirm global productdetail.get retry happened once after DZ returned empty
    assert api_client.get_product_detail.await_count == 2
    assert api_client.get_product_detail.await_args_list[1].kwargs["country"] is None


def test_parse_public_product_preview_strips_suffix_and_rejects_404() -> None:
    from ae_bot.services.enrichment import DirectPublicMetadataEnricher

    html = (
        '<html><head>'
        '<meta property="og:title" content="ESP32-S3 DevKitC-1 Board - AliExpress 502"/>'
        '<meta property="og:image" content="//ae-pic-a1.aliexpress-media.com/kf/abc.jpg"/>'
        '</head></html>'
    )
    parsed = DirectPublicMetadataEnricher.parse_public_product_preview(html, "1005009992121125")
    assert parsed is not None
    assert parsed.product_title == "ESP32-S3 DevKitC-1 Board"
    assert parsed.product_main_image_url == "https://ae-pic-a1.aliexpress-media.com/kf/abc.jpg"

    not_found_html = '<html><head><title>Page Not Found - AliExpress</title></head></html>'
    assert (
        DirectPublicMetadataEnricher.parse_public_product_preview(not_found_html, "999999999999")
        is None
    )


async def test_deal_service_recovers_price_from_pdp_npi_and_enrichment(db: Database) -> None:
    settings = _make_settings()
    product_id = "1005009992121125"
    raw_direct = settings.direct_url_template.format(product_id=product_id)

    api_client = AsyncMock()
    api_client.get_product_detail.return_value = []
    api_client.query_products.return_value = []
    api_client.generate_affiliate_links.return_value = {}
    api_client.get_product_sku_detail.return_value = None
    api_client.smart_match_products.return_value = []

    enricher = AsyncMock()
    enricher.enrich.return_value = EnrichmentResult(
        super_deals_price_usd=4.10,
        coins_price_usd=3.95,
        is_bundle_deal=True,
        bundle_price_usd=3.50,
        source="third_party_api",
    )
    enricher.fetch_public_product_preview.return_value = ProductDetail(
        product_id=product_id,
        product_title="ESP32-S3 DevKitC-1",
        product_detail_url=raw_direct,
    )

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(
        product_id,
        lang="ar",
        hint_sale_price_usd=4.80,
        hint_original_price_usd=8.00,
    )

    assert bundle is not None
    assert bundle.product.effective_price_usd == 4.80
    assert bundle.product.original_price_usd == 8.00
    assert bundle.enrichment.super_deals_price_usd == 4.10
    assert bundle.enrichment.coins_price_usd == 3.95
    assert bundle.enrichment.bundle_price_usd == 3.50
    assert bundle.algeria.matched_coupons == []


async def test_deal_service_full_rapidapi_datahub_fusion_on_non_affiliate_item(
    db: Database,
) -> None:
    """RapidAPI DataHub populates full card (price, 5-star, sales, store %, DZ shipping) for non-affiliate items."""
    from ae_bot.bot.formatter import format_photo_caption

    settings = _make_settings()
    product_id = "1005009992121125"
    raw_coins_hub = settings.coins_hub_url_template.format(product_id=product_id)

    api_client = AsyncMock()
    api_client.get_product_detail.return_value = []
    api_client.get_product_sku_detail.side_effect = AliExpressAPIError(
        message="No permission", code="InsufficientPermission"
    )
    api_client.generate_affiliate_links.return_value = {
        raw_coins_hub: GeneratedLink(
            source_value=raw_coins_hub, promotion_link="https://s.click.aliexpress.com/e/_dh1"
        ),
    }

    enricher = AsyncMock()
    enricher.enrich.return_value = EnrichmentResult(
        title="Seeed Studio AI Hardware Kit",
        image_url="https://ae01.alicdn.com/kf/seeed.jpg",
        sale_price_usd=176.31,
        original_price_usd=210.00,
        super_deals_price_usd=169.99,
        coins_discount_percent=5.0,
        coins_price_usd=167.49,
        is_bundle_deal=False,
        sales_count=26,
        product_score=4.0,
        review_count=18,
        store_name="Seeedstudio AI Hardware Store",
        store_positive_rate=97.5,
        shipping_fee_usd=0.0,
        delivery_days_text="12-20",
        ship_from_country="CN",
        source="rapidapi_datahub",
    )

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(product_id, lang="ar")

    assert bundle is not None
    assert bundle.product.product_title == "Seeed Studio AI Hardware Kit"
    assert bundle.product.effective_price_usd == 176.31
    assert bundle.sku_detail is not None
    assert bundle.sku_detail.product_score == 4.0
    assert bundle.sku_detail.order_number == 26
    assert bundle.algeria.is_free_shipping is True
    assert bundle.algeria.delivery_days_text == "12-20"

    caption = format_photo_caption(bundle, lang="ar")
    assert "$176.31" in caption
    assert "$169.99" in caption
    assert "$167.49" in caption
    assert "4.0/5" in caption
    assert "26+" in caption
    assert "Seeedstudio AI Hardware Store" in caption
    assert "97.5%" in caption
    assert "12-20" in caption
    assert "🎟️" not in caption


async def test_deal_service_zero_key_non_affiliate_passes_title_hint_and_merges_fields(
    db: Database,
) -> None:
    """Non-affiliate item (ESP32-S3) fetches og:title before Tier-2 enrich and merges real USD prices."""
    settings = _make_settings(enable_web_enrichment=True)
    product_id = "1005009992121125"
    raw_direct = settings.direct_url_template.format(product_id=product_id)

    class _PermissionDeniedClientStub:
        def __init__(self) -> None:
            self.sku_called = False
            self.shipping_called = False

        def is_method_permission_denied(self, method: str) -> bool:
            return method in (
                "aliexpress.affiliate.product.sku.detail.get",
                "aliexpress.affiliate.product.shipping.get",
            )

        async def get_product_detail(self, *args: object, **kwargs: object) -> list[ProductDetail]:
            return []

        async def generate_affiliate_links(
            self, *args: object, **kwargs: object
        ) -> dict[str, GeneratedLink]:
            return {}

        async def get_product_sku_detail(self, *args: object, **kwargs: object) -> None:
            self.sku_called = True
            return None

        async def get_product_shipping(self, *args: object, **kwargs: object) -> None:
            self.shipping_called = True
            return None

        async def smart_match_products(self, *args: object, **kwargs: object) -> list[ProductDetail]:
            return []

    api_client = _PermissionDeniedClientStub()
    enricher = AsyncMock()
    enricher.is_tier1_configured = False
    enricher.fetch_public_product_preview.return_value = ProductDetail(
        product_id=product_id,
        product_title="ESP32-S3-DevKitC-1 ESP32-S3 واي فاي بلوتوث BLE 5.0",
        product_main_image_url="https://ae-pic-a1.aliexpress-media.com/kf/esp32.jpg",
        product_detail_url=raw_direct,
    )
    enricher.enrich.return_value = EnrichmentResult(
        title="ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0 Development Board",
        image_url="https://ae-pic-a1.aliexpress-media.com/kf/esp32.jpg",
        sale_price_usd=8.52,
        original_price_usd=9.14,
        welcome_deal_price_usd=4.02,
        is_bundle_deal=False,
        is_choice=True,
        sales_count=663,
        product_score=4.8,
        review_count=53,
        shipping_fee_usd=0.0,
        source="direct_public",
    )

    service = DealService(
        settings=settings,
        api_client=api_client,  # type: ignore[arg-type]
        db=db,
        enricher=enricher,
    )
    bundle = await service.build_deal(product_id, lang="ar")

    assert bundle is not None
    # Permission-denied APIs were skipped cleanly without calling them
    assert api_client.sku_called is False
    assert api_client.shipping_called is False
    # Public og:title was fetched BEFORE enrich and passed as product_title_hint
    enricher.fetch_public_product_preview.assert_awaited_once_with(product_id, lang="ar")
    enrich_kwargs = enricher.enrich.await_args.kwargs
    assert enrich_kwargs["product_title_hint"] == "ESP32-S3-DevKitC-1 ESP32-S3 واي فاي بلوتوث BLE 5.0"

    assert bundle.product.product_title == "ESP32-S3-DevKitC-1 ESP32-S3 واي فاي بلوتوث BLE 5.0"
    assert bundle.product.effective_price_usd == 8.52
    assert bundle.product.original_price_usd == 9.14
    assert bundle.enrichment.welcome_deal_price_usd == 4.02
    assert bundle.enrichment.is_choice is True
    assert bundle.enrichment.is_bundle_deal is False
    assert bundle.sku_detail is not None
    assert bundle.sku_detail.product_score == 4.8
    assert bundle.sku_detail.review_number == 53
    assert bundle.sku_detail.order_number == 663
    assert bundle.algeria.is_free_shipping is True


async def test_deal_service_affiliate_item_enriches_coins_and_normalizes_to_official_price(
    db: Database,
) -> None:
    """Affiliate item passes title & official USD price to enricher and merges Coins/Choice/5★."""
    settings = _make_settings(enable_web_enrichment=True)
    product_id = "1005007038136552"
    raw_direct = settings.direct_url_template.format(product_id=product_id)

    api_client = AsyncMock()
    api_client.get_product_detail.return_value = [
        ProductDetail(
            product_id=product_id,
            product_title="Toocki Cable Organizer Wire Winder USB Cable Management",
            sale_price="24.58",
            original_price="49.16",
            original_price_currency="CNY",
            target_sale_price="3.70",
            target_sale_price_currency="USD",
            target_original_price="7.41",
            target_original_price_currency="USD",
            lastest_volume=48002,
            evaluate_rate="98.3%",
        )
    ]
    api_client.generate_affiliate_links.return_value = {
        raw_direct: GeneratedLink(
            source_value=raw_direct, promotion_link="https://s.click.aliexpress.com/e/_toocki"
        )
    }
    api_client.get_product_sku_detail.return_value = None

    enricher = AsyncMock()
    enricher.is_tier1_configured = False
    enricher.enrich.return_value = EnrichmentResult(
        sale_price_usd=3.71,
        original_price_usd=7.41,
        welcome_deal_price_usd=1.01,
        coins_discount_percent=2.0,
        coins_price_usd=3.64,  # wholesale 3.71 * 0.98 -> should normalize to 3.70 * 0.98 = 3.63!
        is_bundle_deal=False,
        is_choice=True,
        product_score=4.9,
        review_count=3596,
        sales_count=154721,
        shipping_fee_usd=0.0,
        source="direct_public",
    )

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(product_id, lang="ar")

    assert bundle is not None
    enrich_kwargs = enricher.enrich.await_args.kwargs
    assert enrich_kwargs["product_title_hint"] == "Toocki Cable Organizer Wire Winder USB Cable Management"
    assert enrich_kwargs["base_price_usd"] == 3.70

    assert bundle.product.effective_price_usd == 3.70
    assert bundle.product.original_price_usd == 7.41
    assert bundle.enrichment.coins_discount_percent == 2.0
    assert bundle.enrichment.coins_price_usd == 3.63
    assert bundle.enrichment.welcome_deal_price_usd == 1.01
    assert bundle.enrichment.is_choice is True
    assert bundle.sku_detail is not None
    assert bundle.sku_detail.product_score == 4.9
    assert bundle.sku_detail.review_number == 3596
    assert bundle.algeria.is_free_shipping is True


async def test_deal_service_fetches_english_title_hint_for_localized_affiliate_items(
    db: Database,
) -> None:
    """Bug #2 regression: localized Arabic productdetail title triggers EN title lookup for wholesale."""
    settings = _make_settings(enable_web_enrichment=True)
    product_id = "1005007038136552"
    raw_direct = settings.direct_url_template.format(product_id=product_id)

    api_client = AsyncMock()
    api_client.get_product_detail.side_effect = [
        [
            ProductDetail(
                product_id=product_id,
                product_title="Toocki منظم الكابلات سلك اللفاف USB إدارة الكبلات",
                target_sale_price=3.70,
                target_original_price=7.41,
                lastest_volume=48002,
            )
        ],
        [
            ProductDetail(
                product_id=product_id,
                product_title="Toocki Cable Organizer Wire Winder USB Cable Management",
                target_sale_price=3.70,
                target_original_price=7.41,
            )
        ],
    ]
    api_client.generate_affiliate_links.return_value = {
        raw_direct: GeneratedLink(
            source_value=raw_direct, promotion_link="https://s.click.aliexpress.com/e/_toocki"
        )
    }
    api_client.get_product_sku_detail.return_value = None

    enricher = AsyncMock()
    enricher.is_tier1_configured = False
    enricher.enrich.return_value = EnrichmentResult(
        welcome_deal_price_usd=1.01,
        is_choice=True,
        shipping_fee_usd=0.0,
        product_score=4.9,
        review_count=3596,
        sales_count=154721,
        source="direct_public",
    )

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(product_id, lang="ar")

    assert bundle is not None
    # Display title stays localized Arabic, while wholesale enricher gets official English title!
    assert bundle.product.product_title == "Toocki منظم الكابلات سلك اللفاف USB إدارة الكبلات"
    assert api_client.get_product_detail.await_count == 2
    assert api_client.get_product_detail.await_args_list[1].kwargs["target_language"] == "EN"
    assert (
        enricher.enrich.await_args.kwargs["product_title_hint"]
        == "Toocki Cable Organizer Wire Winder USB Cable Management"
    )
    assert enricher.enrich.await_args.kwargs["skip_item_fetch"] is False


async def test_deal_service_non_affiliate_uses_message_text_fallback_and_skips_item_refetch(
    db: Database,
) -> None:
    """Bug #1 + Item #4 regression: when `/item/` preview is blocked, shared message_text rescues title/price."""
    settings = _make_settings(enable_web_enrichment=True)
    product_id = "1005009992121125"
    raw_coins_hub = settings.coins_hub_url_template.format(product_id=product_id)

    api_client = AsyncMock()
    api_client.get_product_detail.return_value = []
    api_client.get_product_sku_detail.return_value = None
    api_client.generate_affiliate_links.return_value = {
        raw_coins_hub: GeneratedLink(
            source_value=raw_coins_hub, promotion_link="https://s.click.aliexpress.com/e/_hub1"
        )
    }

    enricher = AsyncMock()
    enricher.is_tier1_configured = False
    # Simulate `/item/` returning rgv587_flag -> preview returns None
    enricher.fetch_public_product_preview.return_value = None
    enricher.enrich.return_value = EnrichmentResult(
        title="ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0 Development Board",
        image_url="https://ae-pic-a1.aliexpress-media.com/kf/esp32.jpg",
        sale_price_usd=8.52,
        original_price_usd=9.14,
        welcome_deal_price_usd=4.02,
        is_choice=True,
        is_bundle_deal=False,
        shipping_fee_usd=0.0,
        product_score=4.8,
        review_count=53,
        sales_count=663,
        source="direct_public",
    )

    service = DealService(settings=settings, api_client=api_client, db=db, enricher=enricher)
    bundle = await service.build_deal(
        product_id,
        lang="ar",
        message_text=(
            "I just found this on AliExpress: US $8.52 | "
            "ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0 https://a.aliexpress.com/_EzRy7p4"
        ),
    )

    assert bundle is not None
    # skip_item_fetch=True prevents redundant `/item/` refetch inside enrich()
    assert enricher.enrich.await_args.kwargs["skip_item_fetch"] is True
    assert (
        enricher.enrich.await_args.kwargs["product_title_hint"]
        == "ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0"
    )
    assert bundle.product.effective_price_usd == 8.52
    assert bundle.product.original_price_usd == 9.14
    assert bundle.enrichment.welcome_deal_price_usd == 4.02
    assert bundle.algeria.is_free_shipping is True
    assert bundle.sku_detail is not None
    assert bundle.sku_detail.product_score == 4.8
    assert bundle.sku_detail.review_number == 53
