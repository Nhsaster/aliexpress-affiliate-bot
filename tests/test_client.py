from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest
import respx
from pydantic import SecretStr

from ae_bot.aliexpress.client import AliExpressAPIError, AliExpressClient
from ae_bot.aliexpress.models import ProductDetail
from ae_bot.config import Settings

API_URL = "https://api-sg.aliexpress.com/sync"


def _make_settings() -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token=SecretStr("123456:DUMMY_TOKEN"),
        aliexpress_app_key="111222",
        aliexpress_app_secret=SecretStr("dummy_app_secret_123"),
        aliexpress_tracking_id="dz_track",
        aliexpress_api_url=API_URL,
    )


def _decode_form(request: httpx.Request) -> dict[str, str]:
    parsed = parse_qs(request.content.decode("utf-8"), keep_blank_values=True)
    return {k: v[0] for k, v in parsed.items()}


def test_product_detail_price_properties_and_coercion() -> None:
    p = ProductDetail.model_validate(
        {
            "product_id": 1005009876543210,
            "sku_id": 120000111,
            "product_title": "Wireless Earbuds",
            "product_small_image_urls": {"string": ["https://img/1.jpg", "https://img/2.jpg"]},
            "sale_price": "$25.00",
            "target_sale_price": "24.50",
            "target_app_sale_price": "21.99",
            "target_original_price": "44.00",
            "discount": "50%",
            "lastest_volume": "1,250",
            "shop_id": 998877,
            "promo_code_info": {},
        }
    )

    assert p.product_id == "1005009876543210"
    assert p.sku_id == "120000111"
    assert p.shop_id == "998877"
    assert p.product_small_image_urls == ["https://img/1.jpg", "https://img/2.jpg"]
    assert p.effective_price_usd == 21.99
    assert p.original_price_usd == 44.0
    assert p.discount_percent == 50
    assert p.lastest_volume == 1250
    assert p.promo_code_info is None

    # When app price is higher than sale price, prefer lower target_sale_price
    p2 = ProductDetail.model_validate(
        {
            "product_id": "1005001",
            "target_sale_price": "19.99",
            "target_app_sale_price": "22.50",
            "target_original_price": "39.98",
        }
    )
    assert p2.effective_price_usd == 19.99
    assert p2.discount_percent == 50


@respx.mock
async def test_get_product_detail_uses_country_and_unwraps_wrapped_response() -> None:
    captured_form: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_form.update(_decode_form(request))
        return httpx.Response(
            200,
            json={
                "aliexpress_affiliate_productdetail_get_response": {
                    "resp_result": {
                        "resp_code": 200,
                        "resp_msg": "Call succeeds",
                        "result": {
                            "current_record_count": 1,
                            "products": {
                                "product": [
                                    {
                                        "product_id": 100500555555,
                                        "sku_id": 120000999,
                                        "product_title": "Smart Watch",
                                        "product_main_image_url": "https://img/main.jpg",
                                        "target_sale_price": "32.50",
                                        "target_original_price": "65.00",
                                        "discount": "50%",
                                        "evaluate_rate": "97.2%",
                                        "lastest_volume": 420,
                                        "shop_name": "Top Tech Store",
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        )

    respx.post(API_URL).mock(side_effect=handler)

    async with AliExpressClient(_make_settings(), retry_backoff=0.01) as client:
        products = await client.get_product_detail(["100500555555"], country="DZ")

    assert captured_form["method"] == "aliexpress.affiliate.productdetail.get"
    assert captured_form["country"] == "DZ"
    assert "ship_to_country" not in captured_form
    assert captured_form["target_currency"] == "USD"
    assert captured_form["tracking_id"] == "dz_track"
    assert captured_form["simplify"] == "true"
    assert len(products) == 1
    assert products[0].product_id == "100500555555"
    assert products[0].effective_price_usd == 32.50
    assert products[0].shop_name == "Top Tech Store"


@respx.mock
async def test_generate_affiliate_links_retries_missing_with_hot_type_and_batches() -> None:
    calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = _decode_form(request)
        calls.append(form)
        sources = form["source_values"].split(",")
        link_type = form["promotion_link_type"]

        promo_links = []
        for idx, sv in enumerate(sources):
            if link_type == "0" and sv.endswith("bundle"):
                promo_links.append({"source_value": sv, "promotion_link": "", "message": "not normal"})
            else:
                promo_links.append(
                    {
                        "source_value": sv,
                        "promotion_link": f"https://s.click.aliexpress.com/e/t{link_type}_{idx}",
                    }
                )
        return httpx.Response(
            200,
            json={
                "resp_result": {
                    "resp_code": 200,
                    "resp_msg": "Call succeeds",
                    "result": {"promotion_links": promo_links},
                }
            },
        )

    respx.post(API_URL).mock(side_effect=handler)

    # 51 URLs -> 2 batches (50 + 1) for type=0, plus 1 retry batch for type=2 on the 'bundle' URL
    urls = [f"https://www.aliexpress.com/item/{i}.html" for i in range(50)]
    urls.append("https://www.aliexpress.com/ssr/bundle")

    async with AliExpressClient(_make_settings(), retry_backoff=0.01) as client:
        links = await client.generate_affiliate_links(urls, ship_to_country="DZ")

    assert len(calls) == 3
    assert calls[0]["promotion_link_type"] == "0"
    assert len(calls[0]["source_values"].split(",")) == 50
    assert calls[1]["promotion_link_type"] == "0"
    assert calls[2]["promotion_link_type"] == "2"
    assert calls[2]["source_values"] == "https://www.aliexpress.com/ssr/bundle"
    assert links["https://www.aliexpress.com/ssr/bundle"].promotion_link == (
        "https://s.click.aliexpress.com/e/t2_0"
    )
    assert len(links) == 51


@respx.mock
async def test_get_product_sku_detail_envelope_2() -> None:
    respx.post(API_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "result": {
                    "code": 200,
                    "success": True,
                    "result": {
                        "ae_item_info": {
                            "product_id": "100500777",
                            "title": "Mechanical Keyboard",
                            "en_title": "Mechanical Keyboard EN",
                            "store_name": "Key Store",
                            "product_score": "4.8",
                            "review_number": "312",
                            "order_number": "1500",
                        },
                        "ae_item_sku_info": [
                            {
                                "sku_id": 9001,
                                "color": "Black",
                                "sale_price_with_tax": "45.00",
                                "shipping_fees": "0.00",
                                "ship_from_country": "CN",
                                "delivery_days": "12-18",
                                "min_delivery_days": "12",
                                "max_delivery_days": "18",
                            }
                        ],
                    },
                }
            },
        )
    )

    async with AliExpressClient(_make_settings(), retry_backoff=0.01) as client:
        sku_detail = await client.get_product_sku_detail("100500777", ship_to_country="DZ")

    assert sku_detail is not None
    assert sku_detail.product_id == "100500777"
    assert sku_detail.product_score == 4.8
    assert sku_detail.review_number == 312
    assert sku_detail.order_number == 1500
    assert len(sku_detail.skus) == 1
    assert sku_detail.skus[0].shipping_fees == 0.0
    assert sku_detail.skus[0].min_delivery_days == 12


@respx.mock
async def test_get_product_shipping_and_promotion_info_envelope_3() -> None:
    forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = _decode_form(request)
        forms.append(form)
        if form["method"] == "aliexpress.affiliate.product.shipping.get":
            return httpx.Response(
                200,
                json={
                    "resp_result": {
                        "resp_code": 200,
                        "resp_msg": "Call succeeds",
                        "result": {
                            "shipping_fee": "4.25",
                            "ship_from_country": "CN",
                            "delivery_days": "15-25",
                            "min_delivery_days": "15",
                            "max_delivery_days": "25",
                        },
                    }
                },
            )
        # promotion.info.get has root {code: 200, msg, success: True, result: {...}}
        return httpx.Response(
            200,
            json={
                "code": 200,
                "msg": "success",
                "success": True,
                "result": {
                    "promotion_results": [
                        {
                            "product_id": "100500777",
                            "promotions": [
                                {
                                    "offer_type": "COUPON",
                                    "money_off_amount": "5.00",
                                    "minimum_purchase_amount": "39.00",
                                    "generic_redemption_code": "DZ5OFF",
                                    "long_title": "$5 off $39+",
                                }
                            ],
                        }
                    ]
                },
            },
        )

    respx.post(API_URL).mock(side_effect=handler)

    async with AliExpressClient(_make_settings(), retry_backoff=0.01) as client:
        shipping = await client.get_product_shipping(
            product_id="100500777",
            sku_id="9001",
            target_sale_price="45.00",
            ship_to_country="DZ",
        )
        promos = await client.get_promotion_info("100500777", ship_to_country="DZ", currency="USD")

    assert shipping is not None
    assert shipping.shipping_fee == 4.25
    assert shipping.ship_from_country == "CN"
    assert shipping.max_delivery_days == 25
    assert forms[0]["tax_rate"] == "0.00"

    assert forms[1]["currency"] == "USD"
    assert "target_currency" not in forms[1]
    assert len(promos) == 1
    assert promos[0].generic_redemption_code == "DZ5OFF"
    assert promos[0].money_off_amount == 5.0
    assert promos[0].minimum_purchase_amount == 39.0


@respx.mock
async def test_query_hot_products_and_smart_match_country_params() -> None:
    forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = _decode_form(request)
        forms.append(form)
        return httpx.Response(
            200,
            json={
                "resp_result": {
                    "resp_code": 200,
                    "resp_msg": "Call succeeds",
                    "result": {
                        "products": [
                            {
                                "product_id": "100500888",
                                "product_title": "Hot Item",
                                "target_sale_price": "12.99",
                            }
                        ]
                    },
                }
            },
        )

    respx.post(API_URL).mock(side_effect=handler)

    async with AliExpressClient(_make_settings(), retry_backoff=0.01) as client:
        hot = await client.query_hot_products(keywords="mouse", ship_to_country="DZ")
        similar = await client.smart_match_products("100500777", country="DZ")

    assert forms[0]["ship_to_country"] == "DZ"
    assert forms[0]["keywords"] == "mouse"
    assert forms[1]["country"] == "DZ"
    assert forms[1]["device_id"] == "ae_bot_dz_001"
    assert "ship_to_country" not in forms[1]
    assert len(hot) == 1
    assert len(similar) == 1


@respx.mock
async def test_error_responses_and_5xx_retry() -> None:
    # 1. Retry on 503 then succeed
    route = respx.post(API_URL).mock(
        side_effect=[
            httpx.Response(503, text="Service Unavailable"),
            httpx.Response(
                200,
                json={"resp_result": {"resp_code": 200, "result": {"products": []}}},
            ),
        ]
    )
    async with AliExpressClient(_make_settings(), retry_backoff=0.001) as client:
        products = await client.get_product_detail(["1005001"])
    assert products == []
    assert route.call_count == 2

    # 2. TOP error_response
    respx.post(API_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "error_response": {
                    "type": "ISV",
                    "code": "25",
                    "msg": "Invalid signature",
                    "sub_code": "isv.invalid-sign",
                    "request_id": "req-123",
                }
            },
        )
    )
    async with AliExpressClient(_make_settings(), retry_backoff=0.001) as client:
        with pytest.raises(AliExpressAPIError) as exc_info:
            await client.get_product_detail(["1005001"])
    assert exc_info.value.code == "25"
    assert exc_info.value.sub_code == "isv.invalid-sign"
    assert exc_info.value.request_id == "req-123"

    # 3. Flat IOP error
    respx.post(API_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "type": "ISV",
                "code": "IllegalTimestamp",
                "message": "Timestamp expired",
                "request_id": "req-456",
            },
        )
    )
    async with AliExpressClient(_make_settings(), retry_backoff=0.001) as client:
        with pytest.raises(AliExpressAPIError) as exc_info2:
            await client.get_product_detail(["1005001"])
    assert exc_info2.value.code == "IllegalTimestamp"
    assert exc_info2.value.request_id == "req-456"


@respx.mock
async def test_generate_affiliate_links_partitions_same_path_urls_and_retries_omitted() -> None:
    """Regression: AliExpress deduplicates same-(netloc, path) URLs in one CSV batch."""
    from urllib.parse import urlsplit

    batch_calls: list[tuple[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = _decode_form(request)
        sources = form["source_values"].split(",")
        link_type = form["promotion_link_type"]
        batch_calls.append((link_type, sources))

        # Simulate live AliExpress deduplicating duplicate (netloc, path) in one batch (last wins)
        deduped: dict[tuple[str, str], str] = {}
        for sv in sources:
            parts = urlsplit(sv)
            deduped[(parts.netloc.lower(), parts.path.rstrip("/"))] = sv

        promo_links = []
        for idx, sv in enumerate(deduped.values()):
            # Simulate an unexpected omission on a multi-URL batch for bundle_deals
            if len(sources) > 1 and "BundleDeals2" in sv:
                continue
            promo_links.append(
                {
                    "source_value": sv,
                    "promotion_link": f"https://s.click.aliexpress.com/e/t{link_type}_{idx}",
                }
            )
        return httpx.Response(
            200,
            json={
                "resp_result": {
                    "resp_code": 200,
                    "resp_msg": "Call succeeds",
                    "result": {"promotion_links": promo_links},
                }
            },
        )

    respx.post(API_URL).mock(side_effect=handler)

    direct = "https://www.aliexpress.com/item/100500123.html"
    coins_direct = "https://www.aliexpress.com/item/100500123.html?sourceType=620&channel=coin"
    coins_hub = "https://m.aliexpress.com/p/coin-index/index.html?productIds=100500123"
    bundle_deals = "https://www.aliexpress.com/ssr/300000512/BundleDeals2?productIds=100500123"
    super_deals = "https://www.aliexpress.com/item/100500123.html?sourceType=562"

    async with AliExpressClient(_make_settings(), retry_backoff=0.01) as client:
        links = await client.generate_affiliate_links(
            [direct, coins_direct, coins_hub, bundle_deals, super_deals],
            ship_to_country="DZ",
        )

    # All 5 URLs must get clean s.click links with type=0 (no type=2 fallback needed)
    assert len(links) == 5
    for url in (direct, coins_direct, coins_hub, bundle_deals, super_deals):
        assert links[url].promotion_link is not None
        assert links[url].promotion_link.startswith("https://s.click.aliexpress.com/e/t0_")

    # Verify no single call contained two URLs sharing the same (netloc, path)
    for link_type, sources in batch_calls:
        assert link_type == "0"
        keys = [(urlsplit(u).netloc.lower(), urlsplit(u).path.rstrip("/")) for u in sources]
        assert len(keys) == len(set(keys))

    # Verify the omitted bundle_deals URL was retried individually with type=0
    assert ("0", [bundle_deals]) in batch_calls


@respx.mock
async def test_query_hot_products_falls_back_to_product_query_on_insufficient_permission() -> None:
    methods_called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = _decode_form(request)
        methods_called.append(form["method"])
        if form["method"] == "aliexpress.affiliate.hotproduct.query":
            return httpx.Response(
                200,
                json={
                    "error_response": {
                        "type": "ISV",
                        "code": "InsufficientPermission",
                        "msg": "App does not have permission to access this api",
                        "request_id": "req-perm",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "resp_result": {
                    "resp_code": 200,
                    "resp_msg": "Call succeeds",
                    "result": {
                        "products": [
                            {
                                "product_id": "100500999",
                                "product_title": "Fallback Product",
                                "target_sale_price": "19.99",
                            }
                        ]
                    },
                }
            },
        )

    respx.post(API_URL).mock(side_effect=handler)

    async with AliExpressClient(_make_settings(), retry_backoff=0.01) as client:
        items = await client.query_hot_products(keywords="watch", ship_to_country="DZ")

    assert methods_called == [
        "aliexpress.affiliate.hotproduct.query",
        "aliexpress.affiliate.product.query",
    ]
    assert len(items) == 1
    assert items[0].product_id == "100500999"


@respx.mock
async def test_shipping_explicit_tax_rate_and_smart_match_custom_device_id() -> None:
    forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = _decode_form(request)
        forms.append(form)
        if form["method"] == "aliexpress.affiliate.product.shipping.get":
            return httpx.Response(
                200,
                json={
                    "resp_result": {
                        "resp_code": 200,
                        "result": {"shipping_fee": "0.00", "delivery_days": "10-15"},
                    }
                },
            )
        return httpx.Response(
            200,
            json={"resp_result": {"resp_code": 200, "result": {"products": []}}},
        )

    respx.post(API_URL).mock(side_effect=handler)

    async with AliExpressClient(_make_settings(), retry_backoff=0.01) as client:
        await client.get_product_shipping(
            product_id="1005001",
            sku_id="120001",
            target_sale_price="25.00",
            tax_rate="0.19",
        )
        await client.smart_match_products("1005001", device_id="custom_dev_42")

    assert forms[0]["tax_rate"] == "0.19"
    assert forms[1]["device_id"] == "custom_dev_42"


@respx.mock
async def test_api_call_limit_retries_automatically_and_caches_insufficient_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("ae_bot.aliexpress.client.asyncio.sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        form = _decode_form(request)
        if form["method"] == "aliexpress.affiliate.productdetail.get":
            if calls == 1:
                return httpx.Response(
                    200,
                    json={
                        "error_response": {
                            "type": "ISP",
                            "code": "ApiCallLimit",
                            "msg": "Api access frequency exceeds the limit. this ban will last 1 seconds",
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "resp_result": {
                        "resp_code": 200,
                        "result": {
                            "products": [
                                {
                                    "product_id": "100500888",
                                    "product_title": "Retried Product",
                                    "target_sale_price": "12.50",
                                }
                            ]
                        },
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "error_response": {
                    "type": "ISV",
                    "code": "InsufficientPermission",
                    "msg": "App does not have permission to access this api",
                }
            },
        )

    respx.post(API_URL).mock(side_effect=handler)

    async with AliExpressClient(_make_settings(), min_request_interval=0.0) as client:
        products = await client.get_product_detail(["100500888"], country=None)
        assert len(products) == 1
        assert products[0].product_title == "Retried Product"
        assert calls == 2
        assert slept == [1.3]

        # First InsufficientPermission hits the network; second call short-circuits locally.
        with pytest.raises(AliExpressAPIError) as exc1:
            await client.get_product_sku_detail("100500888")
        assert exc1.value.code == "InsufficientPermission"
        assert calls == 3

        with pytest.raises(AliExpressAPIError) as exc2:
            await client.get_product_sku_detail("100500888")
        assert exc2.value.code == "InsufficientPermission"
        assert calls == 3  # No extra network request sent!
