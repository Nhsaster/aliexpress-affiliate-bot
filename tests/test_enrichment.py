from __future__ import annotations

import httpx
import pytest
import respx
from pydantic import SecretStr

from ae_bot.aliexpress.models import EnrichmentResult
from ae_bot.config import Settings
from ae_bot.services.enrichment import (
    CompositeEnricher,
    DirectPublicMetadataEnricher,
    ThirdPartyApiEnricher,
)
from ae_bot.storage.database import Database


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "telegram_bot_token": SecretStr("123456:FAKE_TEST_BOT_TOKEN"),
        "aliexpress_app_key": "FAKE_APP_KEY",
        "aliexpress_app_secret": SecretStr("FAKE_APP_SECRET"),
        "aliexpress_tracking_id": "test_track",
        "enable_web_enrichment": True,
        "enrichment_timeout_seconds": 3.0,
        "enrichment_cache_ttl_minutes": 20,
        "enrichment_cooldown_minutes": 15,
        "enrichment_api_base_url": "",
        "enrichment_api_key": SecretStr(""),
        "enrichment_api_host": "",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


@pytest.fixture
async def db() -> Database:
    database = Database(":memory:")
    await database.init()
    yield database
    await database.close()


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def test_third_party_enricher_rapidapi_headers_and_mapping() -> None:
    settings = _make_settings(
        enrichment_api_base_url="https://api.enrichment.example.test/v1/item",
        enrichment_api_key=SecretStr("FAKE_RAPIDAPI_KEY_123"),
        enrichment_api_host="ae-enrichment.p.rapidapi.com",
    )

    with respx.mock(assert_all_called=True) as mock_router:
        route = mock_router.get("https://api.enrichment.example.test/v1/item").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "coinDiscount": "7%",
                        "bundleDeal": True,
                        "bundlePrice": "4.99",
                        "store": {"positiveRate": "98.4%"},
                    }
                },
            )
        )

        async with httpx.AsyncClient() as client:
            enricher = ThirdPartyApiEnricher(settings=settings, http_client=client)
            assert enricher.is_configured is True
            result = await enricher.enrich("1005001234567890", base_price_usd=20.0)

        assert route.call_count == 1
        req = route.calls[0].request
        assert req.headers["X-RapidAPI-Key"] == "FAKE_RAPIDAPI_KEY_123"
        assert req.headers["X-RapidAPI-Host"] == "ae-enrichment.p.rapidapi.com"
        assert req.url.params["product_id"] == "1005001234567890"
        assert req.url.params["country"] == "DZ"
        assert req.url.params["currency"] == "USD"

        assert result.source == "third_party_api"
        assert result.coins_discount_percent == 7.0
        assert result.coins_price_usd == 18.6
        assert result.is_bundle_deal is True
        assert result.bundle_price_usd == 4.99
        assert result.store_positive_rate == 98.4


async def test_third_party_enricher_bearer_auth_and_error_handling() -> None:
    settings = _make_settings(
        enrichment_api_base_url="https://custom.enrichment.example.test/product",
        enrichment_api_key=SecretStr("FAKE_BEARER_TOKEN_456"),
        enrichment_api_host="",
    )

    with respx.mock(assert_all_called=True) as mock_router:
        route_ok = mock_router.get("https://custom.enrichment.example.test/product").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "coins_discount_percent": 5,
                        "coins_price_usd": 9.5,
                        "storeRating": 96.2,
                    },
                ),
                httpx.Response(503, text="Service Unavailable"),
            ]
        )

        async with httpx.AsyncClient() as client:
            enricher = ThirdPartyApiEnricher(settings=settings, http_client=client)
            res_ok = await enricher.enrich("1005001112223334", base_price_usd=10.0)
            res_err = await enricher.enrich("1005001112223334", base_price_usd=10.0)

        assert route_ok.calls[0].request.headers["Authorization"] == "Bearer FAKE_BEARER_TOKEN_456"
        assert res_ok.coins_price_usd == 9.5
        assert res_ok.store_positive_rate == 96.2
        assert res_err == EnrichmentResult.empty()


async def test_direct_enricher_parses_runparams_and_bundle_ssr() -> None:
    settings = _make_settings()
    product_id = "1005006123456789"
    item_url = settings.direct_url_template.format(product_id=product_id)
    bundle_url = settings.bundle_deals_url_template.format(product_id=product_id)

    item_html = """
    <html><head></head><body>
    <script>
      window.runParams = {
        data: {
          "storeModule": {"positiveRate": "97.8%"},
          "coinInfo": {"coinDiscount": "5%"}
        },
        csrfToken: "dummy"
      };
    </script>
    </body></html>
    """
    bundle_html = f"""
    <html><body>
    <script>
      window._dida_config_ = {{
        "data": {{
          "products": [
            {{"productId": "{product_id}", "bundlePrice": "3.49"}}
          ]
        }}
      }};
    </script>
    </body></html>
    """

    with respx.mock(assert_all_called=True) as mock_router:
        mock_router.get(item_url).mock(return_value=httpx.Response(200, text=item_html))
        mock_router.get(bundle_url).mock(return_value=httpx.Response(200, text=bundle_html))

        async with httpx.AsyncClient(follow_redirects=False) as client:
            enricher = DirectPublicMetadataEnricher(settings=settings, http_client=client)
            result = await enricher.enrich(product_id, base_price_usd=100.0)

    assert result.source == "direct_public"
    assert result.store_positive_rate == 97.8
    assert result.coins_discount_percent == 5.0
    assert result.coins_price_usd == 95.0
    assert result.is_bundle_deal is True
    assert result.bundle_price_usd == 3.49


@pytest.mark.parametrize(
    "challenge_response",
    [
        httpx.Response(429, text="Too Many Requests"),
        httpx.Response(403, text="Forbidden"),
        httpx.Response(
            302,
            headers={"Location": "https://www.aliexpress.com/___tmd___/punish?x5secdata=abc"},
        ),
        httpx.Response(200, text="<html><body>rgv587_flag challenge</body></html>"),
        httpx.Response(200, text="<html><body>Please verify captcha</body></html>"),
    ],
)
async def test_direct_enricher_trips_circuit_breaker_and_recovers_after_cooldown(
    challenge_response: httpx.Response,
) -> None:
    settings = _make_settings(enrichment_cooldown_minutes=15)
    clock = FakeClock(start=500.0)
    product_id = "1005007778889990"
    item_url = settings.direct_url_template.format(product_id=product_id)

    clean_html = (
        '<script>window.runParams = {"storeModule": {"positiveRate": "99.1%"}, '
        '"isBundleDeal": false};</script>'
    )

    with respx.mock(assert_all_called=False) as mock_router:
        route = mock_router.get(item_url).mock(
            side_effect=[challenge_response, httpx.Response(200, text=clean_html)]
        )

        async with httpx.AsyncClient(follow_redirects=False) as client:
            enricher = DirectPublicMetadataEnricher(
                settings=settings, http_client=client, clock=clock
            )

            # 1st call hits challenge -> trips circuit immediately without bypass attempts
            first = await enricher.enrich(product_id, base_price_usd=50.0)
            assert first == EnrichmentResult.empty()
            assert enricher.is_circuit_open is True
            assert enricher.cooldown_remaining_seconds == 900
            assert route.call_count == 1

            # 2nd call during cooldown makes ZERO HTTP requests
            clock.advance(300.0)
            second = await enricher.enrich(product_id, base_price_usd=50.0)
            assert second == EnrichmentResult.empty()
            assert enricher.cooldown_remaining_seconds == 600
            assert route.call_count == 1

            # After cooldown expires, circuit closes and normal fetch succeeds
            clock.advance(601.0)
            assert enricher.is_circuit_open is False
            third = await enricher.enrich(product_id, base_price_usd=50.0)
            assert third.store_positive_rate == 99.1
            assert third.is_bundle_deal is False
            assert route.call_count == 2


async def test_composite_enricher_cache_tier_fallback_and_runtime_toggle(db: Database) -> None:
    settings = _make_settings(
        enrichment_api_base_url="https://api.enrichment.example.test/item",
        enrichment_api_key=SecretStr("FAKE_KEY"),
        enable_web_enrichment=True,
    )
    product_id = "1005004443332221"
    item_url = settings.direct_url_template.format(product_id=product_id)
    bundle_url = settings.bundle_deals_url_template.format(product_id=product_id)

    item_html = '<script>window.runParams = {"coinInfo": {"coinDiscount": "10%"}, "isBundleDeal": false};</script>'

    with respx.mock(assert_all_called=False) as mock_router:
        tier1_route = mock_router.get("https://api.enrichment.example.test/item").mock(
            return_value=httpx.Response(500, text="Tier 1 down")
        )
        tier2_route = mock_router.get(item_url).mock(
            return_value=httpx.Response(200, text=item_html)
        )
        mock_router.get(bundle_url).mock(return_value=httpx.Response(404, text="not found"))

        async with httpx.AsyncClient(follow_redirects=False) as client:
            enricher = CompositeEnricher(settings=settings, db=db, http_client=client)

            # Tier 1 fails -> falls back to Tier 2 -> caches in SQLite
            res1 = await enricher.enrich(product_id, base_price_usd=40.0)
            assert res1.source == "direct_public"
            assert res1.coins_discount_percent == 10.0
            assert res1.coins_price_usd == 36.0
            assert tier1_route.call_count == 1
            assert tier2_route.call_count == 1

            # Second call serves from SQLite cache (no extra network calls)
            res2 = await enricher.enrich(product_id, base_price_usd=40.0)
            assert res2.coins_price_usd == 36.0
            assert tier1_route.call_count == 1
            assert tier2_route.call_count == 1

            # Disable Tier 2 at runtime via DB override
            await db.set_setting("enrichment_enabled", "off")
            res3 = await enricher.enrich("1005009990001112", base_price_usd=20.0)
            assert res3 == EnrichmentResult.empty()

            summary = enricher.status_summary()
            assert summary == {
                "tier1_configured": True,
                "tier1_provider": "custom_api",
                "tier2_enabled": False,
                "circuit_open": False,
                "cooldown_remaining_seconds": 0,
            }


async def test_rapidapi_datahub_item_detail_2_full_extraction_and_headers() -> None:
    settings = _make_settings(
        rapidapi_key=SecretStr("FAKE_RAPIDAPI_DATAHUB_KEY_123"),
        rapidapi_host="aliexpress-datahub.p.rapidapi.com",
        rapidapi_endpoint="item_detail_2",
    )
    payload = {
        "result": {
            "status": {"code": 200, "data": "success"},
            "item": {
                "itemId": "1005009992121125",
                "title": "Seeed Studio reComputer Jetson AI Kit",
                "sales": "26+",
                "averageStar": "4.0",
                "images": ["//ae01.alicdn.com/kf/seeed_main.jpg"],
                "sku": {
                    "def": {
                        "price": "210.00",
                        "promotionPrice": "176.31",
                    }
                },
                "coins": {"discountPercent": 5},
                "superDeals": {"price": "169.99"},
                "bundle": {"isBundle": False},
            },
            "seller": {
                "storeTitle": "Seeedstudio AI Hardware Store",
                "positiveRate": "97.5%",
            },
            "reviews": {"count": 18},
            "delivery": {
                "shippingFrom": "CN",
                "shippingList": [
                    {
                        "shippingFee": 0.0,
                        "shippingFeeFormat": "Free shipping",
                        "estimateDelivery": "12-20",
                    },
                    {
                        "shippingFee": 18.5,
                        "estimateDelivery": "5-9",
                    },
                ],
            },
        }
    }

    with respx.mock(assert_all_called=True) as mock_router:
        route = mock_router.get("https://aliexpress-datahub.p.rapidapi.com/item_detail_2").mock(
            return_value=httpx.Response(200, json=payload)
        )
        async with httpx.AsyncClient() as client:
            enricher = ThirdPartyApiEnricher(settings=settings, http_client=client)
            assert enricher.is_configured is True
            assert enricher.is_rapidapi_datahub is True
            assert enricher.provider_name == "rapidapi_datahub"

            result = await enricher.enrich("1005009992121125", lang="ar")

        req = route.calls[0].request
        assert req.headers["X-RapidAPI-Key"] == "FAKE_RAPIDAPI_DATAHUB_KEY_123"
        assert req.headers["X-RapidAPI-Host"] == "aliexpress-datahub.p.rapidapi.com"
        assert req.url.params["itemId"] == "1005009992121125"
        assert req.url.params["currency"] == "USD"
        assert req.url.params["region"] == "DZ"
        assert req.url.params["locale"] == "ar_MA"

    assert result.source == "rapidapi_datahub"
    assert result.title == "Seeed Studio reComputer Jetson AI Kit"
    assert result.image_url == "https://ae01.alicdn.com/kf/seeed_main.jpg"
    assert result.sale_price_usd == 176.31
    assert result.original_price_usd == 210.0
    assert result.super_deals_price_usd == 169.99
    assert result.coins_discount_percent == 5.0
    assert result.coins_price_usd == 167.49
    assert result.is_bundle_deal is False
    assert result.sales_count == 26
    assert result.product_score == 4.0
    assert result.review_count == 18
    assert result.store_name == "Seeedstudio AI Hardware Store"
    assert result.store_positive_rate == 97.5
    assert result.shipping_fee_usd == 0.0
    assert result.delivery_days_text == "12-20"
    assert result.ship_from_country == "CN"


def test_parse_datahub_item_detail_6_ranges_and_k_sales() -> None:
    from ae_bot.services.enrichment import parse_datahub_payload

    payload = {
        "result": {
            "item": {
                "itemId": "1005007038136552",
                "title": "Toocki Cable Organizer",
                "sales": "10K+",
                "images": ["https://ae01.alicdn.com/kf/toocki.jpg"],
                "price": {
                    "salePrice": {"minPrice": "3.72 - 6.50", "currency": "USD"},
                    "originalPrice": {"minPrice": "7.43 - 12.00", "currency": "USD"},
                },
                "evaluation": {"starRating": "4.9", "totalCount": "1,420"},
                "store": {"storeName": "Toocki Official Store", "positiveRate": "98.8%"},
                "promotions": {
                    "coins": {"discountPercent": 10},
                    "bundle": {"isBundle": True, "bundlePrice": "2.99"},
                },
            },
            "delivery": {
                "shippingList": [
                    {
                        "shippingFeeFormat": "Free shipping",
                        "deliveryDayMin": 10,
                        "deliveryDayMax": 15,
                        "shippingFrom": "CN",
                    }
                ]
            },
        }
    }
    res = parse_datahub_payload(payload)
    assert res.sale_price_usd == 3.72
    assert res.original_price_usd == 7.43
    assert res.coins_discount_percent == 10.0
    assert res.coins_price_usd == 3.35
    assert res.is_bundle_deal is True
    assert res.bundle_price_usd == 2.99
    assert res.sales_count == 10000
    assert res.product_score == 4.9
    assert res.review_count == 1420
    assert res.store_name == "Toocki Official Store"
    assert res.store_positive_rate == 98.8
    assert res.shipping_fee_usd == 0.0
    assert res.delivery_days_text == "10-15"


def test_product_detail_effective_price_usd_ignores_raw_cny() -> None:
    from ae_bot.aliexpress.models import ProductDetail

    # Real 1005007038136552 shape: sale_price is 24.58 CNY while target_sale_price is 3.70 USD
    item = ProductDetail(
        product_id="1005007038136552",
        sale_price="24.58",
        app_sale_price="24.58",
        original_price="49.16",
        original_price_currency="CNY",
        target_sale_price="3.70",
        target_app_sale_price="3.70",
        target_sale_price_currency="USD",
        target_app_sale_price_currency="USD",
        target_original_price="7.41",
        target_original_price_currency="USD",
    )
    assert item.effective_price_usd == 3.70
    assert item.original_price_usd == 7.41

    # When target_* is missing and raw currency is CNY, NEVER leak CNY as USD
    cny_only = ProductDetail(
        product_id="1005007038136552",
        sale_price="24.58",
        original_price="49.16",
        original_price_currency="CNY",
    )
    assert cny_only.effective_price_usd is None
    assert cny_only.original_price_usd is None


async def test_omkarcloud_rapidapi_scraper_mapping_and_params() -> None:
    settings = _make_settings(
        rapidapi_key=SecretStr("FAKE_OMKAR_KEY_789"),
        rapidapi_host="aliexpress-scraper-api1.p.rapidapi.com",
        rapidapi_endpoint="item_detail_2",
    )
    omkar_payload = {
        "title": "ESP32-S3-DevKitC-1 WiFi BLE 5.0 Development Board",
        "image": "https://ae-pic-a1.aliexpress-media.com/kf/esp32.jpg",
        "pricing": {
            "sale_price": 8.52,
            "original_price": 9.14,
        },
        "rating": 4.8,
        "orders_count": 663,
        "reviews_count": 53,
        "store": {
            "name": "ESP Electronics Store",
            "positive_rate_percent": 97.4,
        },
    }

    with respx.mock(assert_all_called=True) as mock_router:
        route = mock_router.get("https://aliexpress-scraper-api1.p.rapidapi.com/product").mock(
            return_value=httpx.Response(200, json=omkar_payload)
        )
        async with httpx.AsyncClient() as client:
            enricher = ThirdPartyApiEnricher(settings=settings, http_client=client)
            result = await enricher.enrich("1005009992121125")

        req = route.calls[0].request
        assert req.url.params["product"] == "1005009992121125"
        assert req.url.params["country_code"] == "US"
        assert req.headers["X-RapidAPI-Key"] == "FAKE_OMKAR_KEY_789"

    assert result.source == "rapidapi_scraper"
    assert result.title == "ESP32-S3-DevKitC-1 WiFi BLE 5.0 Development Board"
    assert result.sale_price_usd == 8.52
    assert result.original_price_usd == 9.14
    assert result.product_score == 4.8
    assert result.sales_count == 663
    assert result.review_count == 53
    assert result.store_name == "ESP Electronics Store"
    assert result.store_positive_rate == 97.4


async def test_feedback_and_bundle_ssr_run_even_when_wholesale_circuit_open() -> None:
    settings = _make_settings()
    clock = FakeClock(start=1000.0)
    bundle_pid = "1005005732527736"
    non_bundle_pid = "1005009992121125"

    feedback_json = {
        "data": {
            "productEvaluationStatistic": {
                "evarageStar": 4.8,
                "totalNum": 53,
                "positiveRate": 96.2,
            }
        }
    }
    bundle_hit_html = (
        '<a class="nnCard" href="//www.aliexpress.com/item/1005005732527736.html'
        '?sourceType=570&amp;pdp_npi=6%40dis%21USD%21US%20%2410.54%21US%20%245.29'
        '%21%21%2169.87%2135.05%21%40abc">card</a>'
    )
    other_cards_html = "\n".join(
        f'<a class="nnCard" href="//www.aliexpress.com/item/100500000000000{i}.html'
        f'?sourceType=570&amp;pdp_npi=6%40dis%21USD%21US%20%2412.00%21US%20%244.99%21%21%21">c{i}</a>'
        for i in range(6)
    )

    with respx.mock(assert_all_called=True) as mock_router:
        fb_route = mock_router.get("https://feedback.aliexpress.com/pc/searchEvaluation.do").mock(
            return_value=httpx.Response(200, json=feedback_json)
        )
        b_hit_route = mock_router.get(
            settings.bundle_deals_url_template.format(product_id=bundle_pid)
        ).mock(return_value=httpx.Response(200, text=bundle_hit_html))
        b_miss_route = mock_router.get(
            settings.bundle_deals_url_template.format(product_id=non_bundle_pid)
        ).mock(return_value=httpx.Response(200, text=other_cards_html))

        async with httpx.AsyncClient(follow_redirects=False) as client:
            enricher = DirectPublicMetadataEnricher(
                settings=settings,
                http_client=client,
                clock=clock,
                wholesale_min_interval=0.0,
            )
            # Force circuit breaker OPEN (simulating wholesale rgv587 cooldown)
            enricher._trip_circuit("rgv587_flag")
            assert enricher.is_circuit_open is True

            res_hit = await enricher.enrich(bundle_pid, product_title_hint="USB Hub 4 Port")
            res_miss = await enricher.enrich(
                non_bundle_pid, product_title_hint="ESP32-S3-DevKitC-1 ESP32"
            )

        assert fb_route.call_count == 2
        assert b_hit_route.call_count == 1
        assert b_miss_route.call_count == 1
        assert "c_tp=USD" in b_hit_route.calls[0].request.headers.get("cookie", "")
        assert "region=DZ" in b_hit_route.calls[0].request.headers.get("cookie", "")

    assert res_hit.is_bundle_deal is True
    assert res_hit.bundle_price_usd == 5.29
    assert res_hit.original_price_usd == 10.54
    assert res_hit.product_score == 4.8
    assert res_hit.review_count == 53

    assert res_miss.is_bundle_deal is False
    assert res_miss.bundle_price_usd is None
    assert res_miss.product_score == 4.8
    assert res_miss.review_count == 53


async def test_wholesale_search_live_fixtures_esp32_watch_toocki_and_challenge() -> None:
    import json

    settings = _make_settings()
    clock = FakeClock(start=2000.0)

    # 1. Exact live 1005009992121125 (ESP32-S3, non-affiliate) wholesale shape
    esp32_item = {
        "productId": "1005009992121125",
        "image": {"imgUrl": "//ae-pic-a1.aliexpress-media.com/kf/esp32.jpg"},
        "title": {"displayTitle": "ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0 Development Board"},
        "prices": {
            "currencySymbol": "US $",
            "originalPrice": {"currencyCode": "USD", "minPrice": 9.14, "cent": 914},
            "salePrice": {"currencyCode": "USD", "minPrice": 4.02, "cent": 402},
        },
        "sellingPoints": [
            {"source": "choice_atm", "tagContent": {}},
            {
                "source": "Free_Shipping_atm",
                "materials": [{"type": "TEXT", "value": "<span>Free shipping</span>"}],
            },
            {"source": "welcomedeal_test", "tagContent": {"tagText": "New shoppers save US $5.12"}},
        ],
        "evaluation": {"starRating": 4.8},
        "trade": {"tradeDesc": "600+ sold"},
        "trace": {
            "pdpParams": {
                "pdp_npi": (
                    "6%40dis%21USD%219.14%214.02%21%21%2160.62%2126.70%21%40abc%211200%21sea"
                    "%21DZ%210%21ABX%211%210%21m03_new_user%3A-29895%3BpisId%3A5000000218636644"
                )
            },
            "utLogMap": {
                "originPriceAmount": "914",
                "salePriceAmount": "402",
                "pro_tool_code": "platformItemSubsidy,bigSaleLimitedDiscount",
                "promotionResultDetails": "5000000218636644:1:450;5000000218418378:1:62",
                "ump_atmospheres": "new_user_platform_allowance,none",
                "real_trade_count": "663",
                "isChoice": "true",
            },
        },
    }

    # 2. Exact live 1005007916078341 (CMF Watch 3 Pro, SuperDeals) wholesale shape
    watch_item = {
        "productId": "1005007916078341",
        "title": {"displayTitle": "CMF BY NOTHING Watch 3 Pro Smart Watch 1.43"},
        "prices": {
            "currencySymbol": "US $",
            "originalPrice": {"currencyCode": "USD", "minPrice": 230.0, "cent": 23000},
            "salePrice": {"currencyCode": "USD", "minPrice": 131.2, "cent": 13120},
        },
        "sellingPoints": [
            {
                "source": "Free_Shipping_atm",
                "materials": [{"type": "TEXT", "value": "<span>Free shipping</span>"}],
            }
        ],
        "evaluation": {"starRating": 4.8},
        "trade": {"tradeDesc": "700+ sold"},
        "trace": {
            "pdpParams": {
                "pdp_npi": (
                    "6%40dis%21USD%21230.00%21131.20%21%21%21230.00%21131.20%21%40abc"
                    "%21m03_new_user%3A-29895%3BpisId%3A5000000218636644"
                )
            },
            "custom": {
                "p4pExtendParam": json.dumps({"store_name": "Nothing Flagship Store"})
            },
            "utLogMap": {
                "originPriceAmount": "23000",
                "salePriceAmount": "13120",
                "pro_tool_code": "platformItemSubsidy,realSuperDeals",
                "promotionResultDetails": "5000000218636644:1:450;5000000218577038:1:9430",
                "ump_atmospheres": "new_user_platform_allowance,real_super_deals",
                "real_trade_count": "724",
                "isChoice": "false",
            },
        },
    }

    # 3. Exact live 1005007038136552 (Toocki Cable Organizer, Coins 2% + mockedSalePrice) shape
    toocki_item = {
        "productId": "1005007038136552",
        "title": {
            "displayTitle": (
                "Toocki Cable Organizer Wire Winder USB Cable Management Protector"
            )
        },
        "prices": {
            "currencySymbol": "US $",
            "salePrice": {"currencyCode": "USD", "minPrice": 1.01, "cent": 101},
        },
        "sellingPoints": [
            {"source": "choice_atm", "materials": []},
            {
                "source": "Free_Shipping_atm",
                "materials": [{"type": "TEXT", "value": "<span>Free shipping</span>"}],
            },
            {
                "source": "flexiCoin_new_atm",
                "materials": [
                    {
                        "type": "TEXT",
                        "value": '<span style="color:#F00633;">Extra 2% off with coins</span>',
                    }
                ],
            },
        ],
        "evaluation": {"starRating": 4.9},
        "trade": {"tradeDesc": "100K+ sold"},
        "trace": {
            "pdpParams": {
                "pdp_npi": (
                    "6%40dis%21USD%217.41%211.01%21%21%2149.16%216.74%21%40abc"
                    "%21m03_new_user%3A-29895%3BpisId%3A5000000218636644"
                )
            },
            "utLogMap": {
                "originPriceAmount": "741",
                "salePriceAmount": "101",
                "mockedSalePrice": "371",
                "pro_tool_code": "mockedSalePrice,platformItemSubsidy",
                "promotionResultDetails": "5000000218636644:1:269",
                "ump_atmospheres": "new_user_platform_allowance,none",
                "real_trade_count": "154721",
                "isChoice": "true",
            },
        },
    }

    def _wrap_init_html(items: list[dict[str, object]]) -> str:
        payload = {"mods": {"itemList": {"content": items}}}
        return (
            "<html><body><script>window._init_data_ = { data: "
            + json.dumps(payload)
            + " };</script></body></html>"
        )

    with respx.mock(assert_all_called=True) as mock_router:
        mock_router.get(
            "https://www.aliexpress.com/w/wholesale-ESP32-S3-DevKitC-1-ESP32.html"
        ).mock(return_value=httpx.Response(200, text=_wrap_init_html([esp32_item])))
        mock_router.get(
            "https://www.aliexpress.com/w/wholesale-CMF-BY-NOTHING-Watch-3.html"
        ).mock(return_value=httpx.Response(200, text=_wrap_init_html([watch_item])))
        # Toocki misses at 5-word slug and matches cleanly at 8-word slug
        mock_router.get(
            "https://www.aliexpress.com/w/wholesale-Toocki-Cable-Organizer-Wire-Winder.html"
        ).mock(return_value=httpx.Response(200, text=_wrap_init_html([{"productId": "999", "prices": {}}])))
        mock_router.get(
            "https://www.aliexpress.com/w/wholesale-Toocki-Cable-Organizer-Wire-Winder-USB-Cable-Management.html"
        ).mock(return_value=httpx.Response(200, text=_wrap_init_html([toocki_item])))
        # Arabic-only title triggers English og:title fallback, then rgv587_flag trips circuit cleanly
        mock_router.get("https://www.aliexpress.com/item/1005008888888888.html").mock(
            return_value=httpx.Response(
                200,
                text='<meta property="og:title" content="Mini Smart Plug WiFi 16A EU - AliExpress"/>',
            )
        )
        punish_route = mock_router.get(
            "https://www.aliexpress.com/w/wholesale-Mini-Smart-Plug-WiFi-16A.html"
        ).mock(return_value=httpx.Response(200, text="<html>rgv587_flag punish</html>"))

        async with httpx.AsyncClient(follow_redirects=False) as client:
            enricher = DirectPublicMetadataEnricher(
                settings=settings,
                http_client=client,
                clock=clock,
                wholesale_min_interval=0.0,
            )

            # 1) ESP32-S3 with mixed Arabic+ASCII title hint
            esp_res = await enricher.fetch_wholesale_search_data(
                "1005009992121125",
                title_hint="ESP32-S3-DevKitC-1 ESP32-S3 واي فاي بلوتوث متوافق BLE 5.0",
            )
            assert esp_res["sale_price_usd"] == 8.52
            assert esp_res["original_price_usd"] == 9.14
            assert esp_res["welcome_deal_price_usd"] == 4.02
            assert esp_res["is_super_deal"] is None
            assert esp_res["super_deals_price_usd"] is None
            assert esp_res["is_choice"] is True
            assert esp_res["shipping_fee_usd"] == 0.0
            assert esp_res["sales_count"] == 663
            assert esp_res["product_score"] == 4.8

            # 2) CMF Watch 3 Pro SuperDeals
            watch_res = await enricher.fetch_wholesale_search_data(
                "1005007916078341",
                title_hint="CMF BY NOTHING Watch 3 Pro Smart Watch 1.43",
            )
            assert watch_res["sale_price_usd"] == 135.70
            assert watch_res["original_price_usd"] == 230.00
            assert watch_res["welcome_deal_price_usd"] == 131.20
            assert watch_res["is_super_deal"] is True
            assert watch_res["super_deals_price_usd"] == 135.70
            assert watch_res["store_name"] == "Nothing Flagship Store"
            assert watch_res["shipping_fee_usd"] == 0.0
            assert watch_res["sales_count"] == 724

            # 3) Toocki Cable Organizer Coins 2% (computed against authoritative $3.70 base!)
            toocki_res = await enricher.fetch_wholesale_search_data(
                "1005007038136552",
                title_hint="Toocki Cable Organizer Wire Winder USB Cable Management Protector",
                base_price_usd=3.70,
            )
            assert toocki_res["sale_price_usd"] == 3.71
            assert toocki_res["original_price_usd"] == 7.41
            assert toocki_res["welcome_deal_price_usd"] == 1.01
            assert toocki_res["coins_discount_percent"] == 2.0
            assert toocki_res["coins_price_usd"] == 3.63
            assert toocki_res["is_choice"] is True
            assert toocki_res["shipping_fee_usd"] == 0.0
            assert toocki_res["sales_count"] == 154721

            # 4) Pure Arabic title -> English og:title fallback -> rgv587_flag trips circuit cleanly
            blocked_res = await enricher.fetch_wholesale_search_data(
                "1005008888888888",
                title_hint="قابس ذكي واي فاي للمنزل",
            )
            assert blocked_res == {}
            assert enricher.is_circuit_open is True
            assert punish_route.call_count == 1
            # Subsequent call during open circuit makes ZERO requests
            again = await enricher.fetch_wholesale_search_data(
                "1005008888888888", title_hint="Mini Smart Plug WiFi 16A EU"
            )
            assert again == {}
            assert punish_route.call_count == 1


async def test_item_challenge_does_not_poison_wholesale_circuit_and_skip_item_fetch() -> None:
    """Bug #1 regression: `/item/` rgv587_flag must NOT disable `/w/wholesale-*.html`."""
    import json

    settings = _make_settings()
    clock = FakeClock(start=3000.0)
    pid1 = "1005009992121125"
    pid2 = "1005007038136552"

    toocki_item = {
        "productId": pid2,
        "title": {"displayTitle": "Toocki Cable Organizer Wire Winder USB"},
        "prices": {
            "currencySymbol": "US $",
            "salePrice": {"currencyCode": "USD", "minPrice": 1.01, "cent": 101},
        },
        "sellingPoints": [
            {"source": "choice_atm", "materials": []},
            {"source": "platformFreeShipping_atm", "materials": []},
        ],
        "evaluation": {"starRating": 4.9},
        "trace": {
            "pdpParams": {
                "pdp_npi": (
                    "6%40dis%21USD%217.41%211.01%21%21%2149.16%216.74%21%40abc"
                    "%21m03_new_user%3A-29895%3BpisId%3A5000000218636644"
                )
            },
            "utLogMap": {
                "originPriceAmount": "741",
                "salePriceAmount": "101",
                "mockedSalePrice": "371",
                "pro_tool_code": "mockedSalePrice,platformItemSubsidy",
                "promotionResultDetails": "5000000218636644:1:269",
                "real_trade_count": "154721",
                "isChoice": "true",
            },
        },
    }
    ws_html = (
        "<script>window._init_data_ = { data: "
        + json.dumps({"mods": {"itemList": {"content": [toocki_item]}}})
        + " };</script>"
    )

    with respx.mock(assert_all_called=False) as mock_router:
        item_route = mock_router.get(settings.direct_url_template.format(product_id=pid1)).mock(
            return_value=httpx.Response(200, text="<html>rgv587_flag</html>")
        )
        ws_route = mock_router.get(
            "https://www.aliexpress.com/w/wholesale-Toocki-Cable-Organizer-Wire-Winder.html"
        ).mock(return_value=httpx.Response(200, text=ws_html))

        async with httpx.AsyncClient(follow_redirects=False) as client:
            enricher = DirectPublicMetadataEnricher(
                settings=settings,
                http_client=client,
                clock=clock,
                wholesale_min_interval=0.0,
            )

            # 1) skip_item_fetch=True avoids calling /item/ at all
            res_skip = await enricher.enrich(pid1, skip_item_fetch=True)
            assert res_skip == EnrichmentResult.empty()
            assert item_route.call_count == 0
            assert enricher.is_item_circuit_open is False
            assert enricher.is_wholesale_circuit_open is False

            # 2) Direct /item/ challenge trips ONLY item breaker, NOT wholesale breaker
            await enricher.enrich(pid1)
            assert item_route.call_count == 1
            assert enricher.is_item_circuit_open is True
            assert enricher.is_wholesale_circuit_open is False

            # 3) Subsequent product with title_hint STILL runs wholesale cleanly (and detects platformFreeShipping_atm)
            res2 = await enricher.enrich(
                pid2,
                base_price_usd=3.70,
                product_title_hint="Toocki Cable Organizer Wire Winder USB",
            )
            assert ws_route.call_count == 1
            assert res2.welcome_deal_price_usd == 1.01
            assert res2.is_choice is True
            assert res2.shipping_fee_usd == 0.0
            assert res2.sales_count == 154721


async def test_shared_http_client_cookie_jar_never_leaks_on_clean_requests() -> None:
    """Bug #3 regression: contaminated cookies in an injected client must never leak."""
    settings = _make_settings()
    pid = "1005009992121125"
    ar_url = f"https://ar.aliexpress.com/item/{pid}.html"
    en_url = f"https://www.aliexpress.com/item/{pid}.html"

    with respx.mock(assert_all_called=True) as mock_router:
        ar_route = mock_router.get(ar_url).mock(
            return_value=httpx.Response(
                200,
                text='<meta property="og:title" content="ESP32-S3 Board - AliExpress"/>',
                headers={"Set-Cookie": "JSESSIONID=dirty_session; Path=/"},
            )
        )
        en_route = mock_router.get(en_url).mock(
            return_value=httpx.Response(
                200,
                text='<meta property="og:title" content="ESP32-S3 Board - AliExpress"/>',
            )
        )

        async with httpx.AsyncClient(follow_redirects=False) as shared_client:
            # Simulate cookies accumulated by a shared client from earlier redirects
            shared_client.cookies.set("JSESSIONID", "leaked_sid", domain="ar.aliexpress.com")
            shared_client.cookies.set("XSRF-TOKEN", "leaked_xsrf", domain="ar.aliexpress.com")
            shared_client.cookies.set("aep_usuc_f", "site=ara&c_tp=DZD", domain="ar.aliexpress.com")
            shared_client.cookies.set("af_ss_a", "leaked_aff", domain="www.aliexpress.com")

            enricher = DirectPublicMetadataEnricher(settings=settings, http_client=shared_client)
            prev_ar = await enricher.fetch_public_product_preview(pid, lang="ar")
            prev_en = await enricher.fetch_public_product_preview(pid, lang="en")

        assert prev_ar is not None
        assert prev_en is not None
        # include_usd_cookie=False (lang="ar") must send ZERO cookies
        assert ar_route.calls[0].request.headers.get("cookie") is None
        # include_usd_cookie=True (lang="en") must send ONLY our explicit USD/DZ cookie
        en_cookie = en_route.calls[0].request.headers.get("cookie", "")
        assert "c_tp=USD" in en_cookie
        assert "region=DZ" in en_cookie
        assert "leaked_aff" not in en_cookie
        assert "dirty_session" not in en_cookie


async def test_composite_enricher_upgrades_priceless_cache_when_title_hint_arrives(
    db: Database,
) -> None:
    """Bare-link -> shared-text upgrade bypasses price-less enrichment cache without force_refresh."""
    import json

    settings = _make_settings(enable_web_enrichment=True)
    pid = "1005009992121125"

    feedback_json = {
        "data": {
            "productEvaluationStatistic": {
                "evarageStar": 4.8,
                "totalNum": 53,
                "positiveRate": 96.2,
            }
        }
    }
    other_bundle_html = "\n".join(
        f'<a class="nnCard" href="//www.aliexpress.com/item/100500000000000{i}.html'
        f'?sourceType=570&amp;pdp_npi=6%40dis%21USD%21US%20%2412.00%21US%20%244.99%21%21%21">c{i}</a>'
        for i in range(6)
    )
    esp32_item = {
        "productId": pid,
        "title": {"displayTitle": "ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0 Development Board"},
        "prices": {
            "currencySymbol": "US $",
            "originalPrice": {"currencyCode": "USD", "minPrice": 9.14, "cent": 914},
            "salePrice": {"currencyCode": "USD", "minPrice": 4.02, "cent": 402},
        },
        "sellingPoints": [{"source": "choice_atm", "materials": []}],
        "evaluation": {"starRating": 4.8},
        "trace": {
            "pdpParams": {
                "pdp_npi": (
                    "6%40dis%21USD%219.14%214.02%21%21%2160.62%2126.70%21%40abc"
                    "%21m03_new_user%3A-29895%3BpisId%3A5000000218636644"
                )
            },
            "utLogMap": {
                "originPriceAmount": "914",
                "salePriceAmount": "402",
                "pro_tool_code": "platformItemSubsidy,bigSaleLimitedDiscount",
                "promotionResultDetails": "5000000218636644:1:450;5000000218418378:1:62",
                "ump_atmospheres": "new_user_platform_allowance,none",
                "real_trade_count": "663",
                "isChoice": "true",
            },
        },
    }
    ws_html = (
        "<script>window._init_data_ = { data: "
        + json.dumps({"mods": {"itemList": {"content": [esp32_item]}}})
        + " };</script>"
    )

    with respx.mock(assert_all_called=True) as mock_router:
        mock_router.get("https://feedback.aliexpress.com/pc/searchEvaluation.do").mock(
            return_value=httpx.Response(200, json=feedback_json)
        )
        mock_router.get(settings.bundle_deals_url_template.format(product_id=pid)).mock(
            return_value=httpx.Response(200, text=other_bundle_html)
        )
        ws_route = mock_router.get(
            "https://www.aliexpress.com/w/wholesale-ESP32-S3-DevKitC-1-ESP32.html"
        ).mock(return_value=httpx.Response(200, text=ws_html))

        async with httpx.AsyncClient(follow_redirects=False) as client:
            tier2 = DirectPublicMetadataEnricher(
                settings=settings, http_client=client, wholesale_min_interval=0.0
            )
            enricher = CompositeEnricher(settings=settings, db=db, tier2=tier2)

            # 1) Bare-link pass caches rating + bundle=False with sale_price_usd=None
            bare_res = await enricher.enrich(
                pid, force_refresh=False, product_title_hint=None, skip_item_fetch=True
            )
            assert bare_res.sale_price_usd is None
            assert bare_res.product_score == 4.8
            assert bare_res.is_bundle_deal is False
            assert ws_route.call_count == 0

            # 2) Shared-text pass with force_refresh=False upgrades the price-less cache immediately
            upgraded = await enricher.enrich(
                pid,
                force_refresh=False,
                product_title_hint="ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0",
                skip_item_fetch=True,
            )
            assert ws_route.call_count == 1
            assert upgraded.sale_price_usd == 8.52
            assert upgraded.original_price_usd == 9.14
            assert upgraded.welcome_deal_price_usd == 4.02
            assert upgraded.is_choice is True
            assert upgraded.sales_count == 663

            # 3) Subsequent request now serves the upgraded entry from cache (0 extra wholesale calls)
            cached_again = await enricher.enrich(
                pid,
                force_refresh=False,
                product_title_hint="ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0",
                skip_item_fetch=True,
            )
            assert ws_route.call_count == 1
            assert cached_again.sale_price_usd == 8.52
