from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import respx

from ae_bot.services.link_extractor import (
    LinkExtractor,
    extract_product_id_from_url,
    is_allowed_fetch_url,
)
from ae_bot.storage.database import Database


@pytest.fixture
async def db() -> Database:
    database = Database(":memory:")
    await database.init()
    yield database
    await database.close()


@pytest.mark.parametrize(
    ("url", "expected_id"),
    [
        ("https://www.aliexpress.com/item/1005006123456789.html", "1005006123456789"),
        ("https://m.aliexpress.com/item/1005006123456789.html?spm=a2g0n", "1005006123456789"),
        ("https://ar.aliexpress.com/item/1005006123456789.html", "1005006123456789"),
        ("https://fr.aliexpress.com/item/1005006123456789.html", "1005006123456789"),
        ("https://es.aliexpress.us/item/1005006123456789.html", "1005006123456789"),
        ("https://pt.aliexpress.ru/item/1005006123456789.html", "1005006123456789"),
        ("https://www.aliexpress.com/i/32912345678.html", "32912345678"),
        (
            "https://m.aliexpress.com/p/coin-index/index.html"
            "?_immersiveMode=true&from=syicon&productIds=1005006123456789:12000035678901234",
            "1005006123456789",
        ),
        (
            "https://www.aliexpress.com/ssr/300000512/BundleDeals2"
            "?pha_manifest=ssr&productIds=1005009998887776:120000111222",
            "1005009998887776",
        ),
        (
            "https://star.aliexpress.com/share/share.htm"
            "?redirectUrl=https%3A%2F%2Fwww.aliexpress.com%2Fitem%2F1005007776665554.html%3Fsrc%3Dapp",
            "1005007776665554",
        ),
        (
            "https://a.aliexpress.com/share"
            "?dl_target_url=https%3A%2F%2Fm.aliexpress.com%2Fitem%2F1005008887776665.html",
            "1005008887776665",
        ),
    ],
)
def test_extract_product_id_from_url_variants(url: str, expected_id: str) -> None:
    assert extract_product_id_from_url(url) == expected_id


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/item/1005006123456789.html",
        "http://localhost/item/1005006123456789.html",
        "http://169.254.169.254/latest/meta-data/",
        "https://evil.com/item/1005006123456789.html",
        "https://aliexpress.com.evil.com/item/1005006123456789.html",
        "https://notaliexpress.com/item/1005006123456789.html",
        "https://aliexpress.com@127.0.0.1/item/1005006123456789.html",
        "file:///etc/passwd",
        "ftp://www.aliexpress.com/item/1005006123456789.html",
        "https://www.aliexpress.com:8080/item/1005006123456789.html",
    ],
)
def test_ssrf_allowlist_rejects_disallowed_urls(bad_url: str) -> None:
    assert is_allowed_fetch_url(bad_url) is False


@pytest.mark.parametrize(
    "good_url",
    [
        "https://www.aliexpress.com/item/1005006123456789.html",
        "https://a.aliexpress.com/_mKxYz12",
        "https://s.click.aliexpress.com/e/_DlAbCdE",
        "https://star.aliexpress.com/share/share.htm",
        "https://m.aliexpress.us/item/1005006123456789.html",
        "https://aliexpress.ru/item/1005006123456789.html",
        "https://gw.alicdn.com/some/redirect",
        "https://click.alibaba.com/redirect",
    ],
)
def test_ssrf_allowlist_accepts_aliexpress_domains(good_url: str) -> None:
    assert is_allowed_fetch_url(good_url) is True


async def test_find_candidates_multilingual_share_text_and_entities(db: Database) -> None:
    extractor = LinkExtractor(db=db)
    try:
        arabic_share = (
            "لقد وجدت هذا المنتج الرائع على AliExpress! US $19.99 | سماعة بلوتوث "
            "https://a.aliexpress.com/_mArShare، شكرا"
        )
        assert extractor.find_candidates(arabic_share) == ["https://a.aliexpress.com/_mArShare"]

        french_share = (
            "J'ai trouvé cet article incroyable sur AliExpress! "
            "https://fr.aliexpress.com/item/1005001112223334.html!"
        )
        assert extractor.find_candidates(french_share) == [
            "https://fr.aliexpress.com/item/1005001112223334.html"
        ]

        # Telegram UTF-16 entity slicing with leading emoji (2 UTF-16 code units!)
        text_with_emoji = "🔥 Check a.aliexpress.com/_mEntity1 now"
        prefix_utf16_len = len("🔥 Check ".encode("utf-16-le")) // 2
        url_utf16_len = len("a.aliexpress.com/_mEntity1".encode("utf-16-le")) // 2
        entities = [
            SimpleNamespace(
                type="text_link",
                url="https://www.aliexpress.com/item/1005005556667778.html",
            ),
            SimpleNamespace(type="url", offset=prefix_utf16_len, length=url_utf16_len),
            SimpleNamespace(type="text_link", url="https://evil.example.com/item/100500999.html"),
        ]
        found = extractor.find_candidates(text_with_emoji, entities=entities)
        assert found == [
            "https://www.aliexpress.com/item/1005005556667778.html",
            "https://a.aliexpress.com/_mEntity1",
        ]
    finally:
        await extractor.aclose()


async def test_bare_product_id_handling(db: Database) -> None:
    extractor = LinkExtractor(db=db)
    try:
        text = "Check 1005006123456789 or call +213555123456"
        assert extractor.find_candidates(text, allow_bare_id=False) == []
        assert extractor.find_candidates(text, allow_bare_id=True) == ["1005006123456789"]

        resolved = await extractor.resolve_product_ids(text, allow_bare_id=True)
        assert resolved == ["1005006123456789"]

        # Should not emit duplicate bare ID when ID is already inside a URL
        url_text = "https://www.aliexpress.com/item/1005006123456789.html"
        assert extractor.find_candidates(url_text, allow_bare_id=True) == [url_text]
    finally:
        await extractor.aclose()


async def test_multi_hop_redirect_resolution_and_db_cache(db: Database) -> None:
    short_url = "https://a.aliexpress.com/_mChain1"
    mid_url = "https://s.click.aliexpress.com/e/_MidHop"
    final_url = "https://www.aliexpress.com/item/1005001234567890.html?spm=test"

    with respx.mock(assert_all_called=True) as mock_router:
        route1 = mock_router.get(short_url).mock(
            return_value=httpx.Response(302, headers={"Location": mid_url})
        )
        route2 = mock_router.get(mid_url).mock(
            return_value=httpx.Response(301, headers={"Location": final_url})
        )

        async with httpx.AsyncClient(follow_redirects=False) as client:
            extractor = LinkExtractor(db=db, http_client=client)
            ids = await extractor.resolve_product_ids(f"Look at {short_url}")
            assert ids == ["1005001234567890"]
            assert route1.call_count == 1
            assert route2.call_count == 1

            # Verify cached in SQLite — second call makes zero extra HTTP requests
            assert await db.get_cached_url(short_url) == "1005001234567890"
            ids_cached = await extractor.resolve_product_ids(short_url)
            assert ids_cached == ["1005001234567890"]
            assert route1.call_count == 1
            assert route2.call_count == 1


@pytest.mark.parametrize(
    ("html_body", "expected_id"),
    [
        (
            '<html><head><meta http-equiv="refresh" '
            'content="0;url=https://www.aliexpress.com/item/1005002223334445.html"></head></html>',
            "1005002223334445",
        ),
        (
            '<html><head><link rel="canonical" '
            'href="https://www.aliexpress.com/item/1005003334445556.html"></head></html>',
            "1005003334445556",
        ),
        (
            '<html><head><meta property="og:url" '
            'content="https://m.aliexpress.com/item/1005004445556667.html"></head></html>',
            "1005004445556667",
        ),
        (
            '<script>window.location.replace("https:\\/\\/www.aliexpress.com\\/item\\/1005005556667778.html");</script>',
            "1005005556667778",
        ),
        (
            '<script>window.runParams = {"productId": "1005006667778889"};</script>',
            "1005006667778889",
        ),
    ],
)
async def test_html_redirect_and_metadata_extraction(
    db: Database,
    html_body: str,
    expected_id: str,
) -> None:
    short_url = f"https://a.aliexpress.com/_html_{expected_id}"
    with respx.mock(assert_all_called=True) as mock_router:
        mock_router.get(short_url).mock(return_value=httpx.Response(200, text=html_body))

        async with httpx.AsyncClient(follow_redirects=False) as client:
            extractor = LinkExtractor(db=db, http_client=client)
            resolved = await extractor.resolve_product_ids(short_url)
            assert resolved == [expected_id]


async def test_ssrf_blocks_mid_chain_redirect_to_internal_ip(db: Database) -> None:
    short_url = "https://a.aliexpress.com/_evil_redirect"
    internal_url = "http://169.254.169.254/latest/meta-data/"

    with respx.mock(assert_all_called=False) as mock_router:
        short_route = mock_router.get(short_url).mock(
            return_value=httpx.Response(302, headers={"Location": internal_url})
        )
        internal_route = mock_router.get(internal_url).mock(
            return_value=httpx.Response(200, text="secret-metadata")
        )

        async with httpx.AsyncClient(follow_redirects=False) as client:
            extractor = LinkExtractor(db=db, http_client=client)
            assert await extractor.resolve_product_ids(short_url) == []
            assert short_route.call_count == 1
            assert internal_route.call_count == 0

            # Disallowed candidate directly passed to resolve_candidate makes zero requests
            assert await extractor.resolve_candidate(internal_url) is None
            assert internal_route.call_count == 0


async def test_challenge_page_and_max_hops_stop_cleanly(db: Database) -> None:
    punish_url = "https://a.aliexpress.com/_punish"
    loop_urls = [f"https://a.aliexpress.com/_hop{i}" for i in range(8)]

    with respx.mock(assert_all_called=False) as mock_router:
        mock_router.get(punish_url).mock(
            return_value=httpx.Response(
                200, text="<html><body>___tmd___/punish rgv587_flag</body></html>"
            )
        )
        for idx in range(7):
            mock_router.get(loop_urls[idx]).mock(
                return_value=httpx.Response(302, headers={"Location": loop_urls[idx + 1]})
            )

        async with httpx.AsyncClient(follow_redirects=False) as client:
            extractor = LinkExtractor(db=db, http_client=client)
            assert await extractor.resolve_product_ids(punish_url) == []
            assert await extractor.resolve_product_ids(loop_urls[0]) == []


async def test_order_deduplication_and_max_items_limit(db: Database) -> None:
    extractor = LinkExtractor(db=db)
    try:
        message = (
            "1: https://www.aliexpress.com/item/1005000000000001.html "
            "dup: https://m.aliexpress.com/item/1005000000000001.html "
            "2: https://fr.aliexpress.com/item/1005000000000002.html "
            "3: https://ar.aliexpress.com/item/1005000000000003.html "
            "4: https://www.aliexpress.com/item/1005000000000004.html"
        )
        ids = await extractor.resolve_product_ids(message, max_items=3)
        assert ids == [
            "1005000000000001",
            "1005000000000002",
            "1005000000000003",
        ]
    finally:
        await extractor.aclose()


async def test_extract_pdp_npi_usd_prices_and_ignore_non_usd(db: Database) -> None:
    from ae_bot.services.link_extractor import extract_pdp_npi_prices

    usd_url = (
        "https://www.aliexpress.com/item/1005007916078341.html"
        "?pdp_npi=6%40dis%21USD%21230.00%21135.70%21%21%21230.00%21135.70%21%40abc"
    )
    assert extract_pdp_npi_prices(usd_url) == (135.7, 230.0)

    eur_url = (
        "https://fr.aliexpress.com/item/1005007916078341.html"
        "?pdp_npi=6%40dis%21EUR%21200.00%21120.00%21%21%21"
    )
    assert extract_pdp_npi_prices(eur_url) == (None, None)

    # Regression: BundleDeals2 / SSR pdp_npi carries "US $5.29" / "$10.54" currency prefixes
    bundle_prefixed_url = (
        "https://www.aliexpress.com/item/1005005732527736.html"
        "?sourceType=570&amp;pdp_npi=6%40dis%21USD%21US%20%2410.54%21US%20%245.29%21%21%2169.87%2135.05%21%40abc"
    )
    assert extract_pdp_npi_prices(bundle_prefixed_url) == (5.29, 10.54)

    dollar_prefixed_url = (
        "https://www.aliexpress.com/item/1005005732527736.html"
        "?pdp_npi=6%40dis%21USD%21%241,250.50%21%24999.99%21%21%21"
    )
    assert extract_pdp_npi_prices(dollar_prefixed_url) == (999.99, 1250.5)

    dzd_url = (
        "https://ar.aliexpress.com/item/1005005732527736.html"
        "?pdp_npi=6%40dis%21DZD%212%2C251.23%20DA%211%2C017.14%20DA%21%21%21"
    )
    assert extract_pdp_npi_prices(dzd_url) == (None, None)

    extractor = LinkExtractor(db=db)
    try:
        items = await extractor.resolve_products(usd_url)
        assert len(items) == 1
        assert items[0].product_id == "1005007916078341"
        assert items[0].sale_price_usd == 135.7
        assert items[0].original_price_usd == 230.0
    finally:
        await extractor.aclose()


def test_extract_title_hint_from_message_text() -> None:
    from ae_bot.services.link_extractor import extract_title_hint_from_message_text

    en_share = (
        "I just found this on AliExpress: US $8.52 | "
        "ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0 https://a.aliexpress.com/_EzRy7p4"
    )
    assert (
        extract_title_hint_from_message_text(en_share)
        == "ESP32-S3-DevKitC-1 ESP32-S3 WiFi BLE 5.0"
    )

    ar_share = (
        "لقد وجدت هذا المنتج الرائع على AliExpress! US $19.99 | "
        "ESP32-S3-DevKitC-1 وحدة تطوير لاسلكية https://a.aliexpress.com/_mArShare"
    )
    assert extract_title_hint_from_message_text(ar_share) == "ESP32-S3-DevKitC-1 وحدة تطوير لاسلكية"

    # Bare URLs, bare IDs, and short generic captions return None
    assert extract_title_hint_from_message_text("https://a.aliexpress.com/_EzRy7p4") is None
    assert extract_title_hint_from_message_text("1005009992121125") is None
    assert extract_title_hint_from_message_text("Deal photo!") is None
    assert extract_title_hint_from_message_text("Check out https://a.aliexpress.com/_EzRy7p4") is None
