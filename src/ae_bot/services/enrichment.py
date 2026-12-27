"""Two-tier pluggable product metadata enrichment with circuit-breaker protection.

Tier 1: Optional configured third-party enrichment API (e.g. RapidAPI or custom JSON endpoint).
Tier 2: Direct public SSR metadata inspection with strict anti-bot challenge detection and
        monotonic circuit-breaker backoff (never solves or bypasses CAPTCHAs).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable
from urllib.parse import unquote, urljoin

import httpx
from bs4 import BeautifulSoup

from ae_bot.aliexpress.models import EnrichmentResult, ProductDetail
from ae_bot.config import Settings
from ae_bot.services.link_extractor import extract_pdp_npi_prices, is_allowed_fetch_url
from ae_bot.storage.database import Database

logger = logging.getLogger(__name__)

_AE_TITLE_SUFFIX_RE = re.compile(r"\s*[-–|]\s*AliExpress(?:\s+\d+)?\s*$", re.IGNORECASE)
_NOT_FOUND_TITLE_MARKERS: tuple[str, ...] = (
    "page not found",
    "404",
    "sorry, we can't find that page",
    "item is no longer available",
)
_LANG_TO_PUBLIC_HOST: dict[str, str] = {
    "ar": "ar.aliexpress.com",
    "dz": "ar.aliexpress.com",
    "fr": "fr.aliexpress.com",
    "en": "www.aliexpress.com",
}

_CHALLENGE_MARKERS: tuple[str, ...] = (
    "___tmd___/punish",
    "rgv587_flag",
    "x5sec",
    "captcha",
)

_USD_DZ_COOKIE_HEADER = (
    "aep_usuc_f=site=glo&c_tp=USD&region=DZ&b_locale=en_US&ae_u_p_s=2; intl_locale=en_US"
)
_FEEDBACK_EVAL_URL = "https://feedback.aliexpress.com/pc/searchEvaluation.do"
_WHOLESALE_SEARCH_URL_TEMPLATE = "https://www.aliexpress.com/w/wholesale-{slug}.html"
_DEFAULT_WHOLESALE_MIN_INTERVAL = 1.2

_PUBLIC_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,fr;q=0.7,ar;q=0.6",
}

_MOBILE_PUBLIC_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_JSON_PUBLIC_HEADERS: dict[str, str] = {
    "User-Agent": _PUBLIC_HEADERS["User-Agent"],
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.aliexpress.com/",
}

_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)")
_RUNPARAMS_START_RE = re.compile(r"window\.runParams\s*=\s*\{", re.IGNORECASE)
_RUNPARAMS_DATA_RE = re.compile(r"\bdata\s*:\s*\{")
_INIT_DATA_START_RE = re.compile(r"(?:window\.)?_init_data_\s*=\s*\{", re.IGNORECASE)
_DIDA_CONFIG_RE = re.compile(r"(?:window\.)?_dida_config_(?:\._init_data_)?\s*=\s*\{", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_COINS_SELLING_POINT_RE = re.compile(r"extra\s+(\d+(?:\.\d+)?)\s*%\s+off\s+with\s+coins", re.IGNORECASE)
_PERCENT_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_PIS_ID_RE = re.compile(r"pisId:(\d+)", re.IGNORECASE)
_BUNDLE_CARD_HREF_RE = re.compile(
    r"""href\s*=\s*["']((?:https?:)?//[^"']*aliexpress\.com/item/(\d{9,20})\.html\?[^"']+)["']""",
    re.IGNORECASE,
)
_POSITIVE_RATE_RE = re.compile(
    r"""["'](?:positiveRate|storePositiveRate|sellerPositiveRate)["']\s*:\s*["']?(\d{1,3}(?:\.\d+)?)%?["']?""",
    re.IGNORECASE,
)
_COINS_PCT_RE = re.compile(
    r"""["'](?:coins_discount_percent|coinDiscountPercent|coinsDiscount|coinDiscount|extraCoinDiscount)["']\s*:\s*["']?(\d{1,2}(?:\.\d+)?)%?["']?""",
    re.IGNORECASE,
)
_COINS_PRICE_RE = re.compile(
    r"""["'](?:coins_price_usd|coinsPrice|coinPrice)["']\s*:\s*["']?\$?(\d+(?:\.\d+)?)["']?""",
    re.IGNORECASE,
)
_BUNDLE_FLAG_RE = re.compile(
    r"""["'](?:is_bundle_deal|isBundleDeal|bundleDeal)["']\s*:\s*(true|false)""",
    re.IGNORECASE,
)
_BUNDLE_PRICE_RE = re.compile(
    r"""["'](?:bundle_price_usd|bundlePrice|choiceBundlePrice)["']\s*:\s*["']?\$?(\d+(?:\.\d+)?)["']?""",
    re.IGNORECASE,
)
_SUPER_DEALS_PRICE_RE = re.compile(
    r"""["'](?:super_deals_price_usd|superDealsPrice|superDealPrice|bigSavePrice)["']\s*:\s*["']?\$?(\d+(?:\.\d+)?)["']?""",
    re.IGNORECASE,
)


@runtime_checkable
class EnrichmentProvider(Protocol):
    """Protocol implemented by enrichment tiers."""

    async def enrich(
        self,
        product_id: str,
        base_price_usd: float | None = None,
    ) -> EnrichmentResult: ...


def has_enrichment_data(result: EnrichmentResult) -> bool:
    """Return True if *result* contains at least one populated enrichment attribute."""
    return any(
        val is not None
        for val in (
            result.title,
            result.image_url,
            result.sale_price_usd,
            result.original_price_usd,
            result.welcome_deal_price_usd,
            result.super_deals_price_usd,
            result.is_super_deal,
            result.coins_discount_percent,
            result.coins_price_usd,
            result.is_bundle_deal,
            result.bundle_price_usd,
            result.is_choice,
            result.sales_count,
            result.product_score,
            result.review_count,
            result.store_name,
            result.store_positive_rate,
            result.shipping_fee_usd,
            result.delivery_days_text,
        )
    )


def compute_coins_price(
    base_price_usd: float | None,
    coins_discount_percent: float | None,
) -> float | None:
    """Calculate the discounted USD price after applying a coins percentage."""
    if (
        base_price_usd is None
        or base_price_usd <= 0
        or coins_discount_percent is None
        or not (0 < coins_discount_percent < 100)
    ):
        return None
    return round(base_price_usd * (1.0 - coins_discount_percent / 100.0), 2)


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        for key in ("value", "amount", "formattedAmount", "minAmount", "price"):
            if key in value:
                nested = _parse_float(value[key])
                if nested is not None:
                    return nested
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _parse_percent(value: Any, *, max_val: float = 100.0) -> float | None:
    parsed = _parse_float(value)
    if parsed is None or parsed <= 0 or parsed > max_val:
        return None
    return round(parsed, 2)


def _parse_price(value: Any) -> float | None:
    parsed = _parse_float(value)
    if parsed is None or parsed <= 0:
        return None
    return round(parsed, 2)


def _parse_optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    return None


def _parse_sales_count(value: Any) -> int | None:
    """Parse sales/review counts such as 26, '26+', '1,240+', '10K+', or '1.5K'."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 else None
    text = str(value).strip().replace(",", "").upper()
    if not text:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*([KM])?", text)
    if not match:
        return None
    try:
        num = float(match.group(1))
    except ValueError:
        return None
    suffix = match.group(2)
    if suffix == "K":
        num *= 1_000
    elif suffix == "M":
        num *= 1_000_000
    result = int(round(num))
    return result if result >= 0 else None


def _parse_star_score(value: Any) -> float | None:
    parsed = _parse_float(value)
    if parsed is None or parsed <= 0 or parsed > 5.0:
        return None
    return round(parsed, 2)


def _parse_shipping_fee(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2) if float(value) >= 0 else None
    if isinstance(value, dict):
        for key in ("value", "amount", "fee", "price", "shippingFee", "formattedAmount"):
            if key in value:
                nested = _parse_shipping_fee(value[key])
                if nested is not None:
                    return nested
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if "free" in text or "مجاني" in text or "gratuit" in text:
        return 0.0
    parsed = _parse_float(text)
    if parsed is None or parsed < 0:
        return None
    return round(parsed, 2)


def _normalize_image_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.startswith("//"):
        return f"https:{cleaned}"
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return None


def _parse_min_price_value(value: Any) -> float | None:
    """Parse single prices or ranges like '12.50 - 18.00' into the minimum positive USD float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        for key in ("minPrice", "minAmount", "value", "amount", "price", "formattedAmount"):
            if key in value:
                nested = _parse_min_price_value(value[key])
                if nested is not None:
                    return nested
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2) if float(value) > 0 else None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    matches = _NUMBER_RE.findall(text)
    positives: list[float] = []
    for token in matches:
        try:
            val = float(token)
            if val > 0:
                positives.append(val)
        except ValueError:
            continue
    return round(min(positives), 2) if positives else None


_DATAHUB_LOCALE_MAP: dict[str, str] = {
    "ar": "ar_MA",
    "dz": "ar_MA",
    "fr": "fr_FR",
}


def parse_datahub_payload(
    payload: dict[str, Any],
    base_price_usd: float | None = None,
    *,
    source: str = "rapidapi_datahub",
) -> EnrichmentResult:
    """Parse AliExpress DataHub (item_detail_2 / item_detail_6) and generic Tier-1 JSON payloads."""
    result_node = payload.get("result")
    if isinstance(result_node, dict) and isinstance(result_node.get("result"), dict):
        result_node = result_node["result"]
    root = result_node if isinstance(result_node, dict) else payload

    item = root.get("item") if isinstance(root.get("item"), dict) else root
    seller = (
        root.get("seller")
        if isinstance(root.get("seller"), dict)
        else (
            item.get("seller")
            if isinstance(item.get("seller"), dict)
            else (item.get("store") if isinstance(item.get("store"), dict) else {})
        )
    )
    delivery = (
        root.get("delivery")
        if isinstance(root.get("delivery"), dict)
        else (item.get("delivery") if isinstance(item.get("delivery"), dict) else {})
    )
    reviews = (
        root.get("reviews")
        if isinstance(root.get("reviews"), dict)
        else (
            item.get("evaluation")
            if isinstance(item.get("evaluation"), dict)
            else (item.get("reviews") if isinstance(item.get("reviews"), dict) else {})
        )
    )

    # 1. Title & primary product image
    raw_title = item.get("title") or item.get("subject") or root.get("title")
    title = str(raw_title).strip() if isinstance(raw_title, str) and raw_title.strip() else None

    image_url: str | None = None
    for img_key in ("images", "allImageUrls", "imageUrls"):
        imgs = item.get(img_key)
        if isinstance(imgs, list):
            for candidate in imgs:
                normalized = _normalize_image_url(candidate)
                if normalized:
                    image_url = normalized
                    break
        if image_url:
            break
    if not image_url:
        image_url = _normalize_image_url(
            item.get("image") or item.get("imageUrl") or item.get("mainImage")
        )

    # 2. Base / promotion prices from DataHub `sku.def`, `sku.base`, or `price` objects
    sale_price: float | None = None
    orig_price: float | None = None

    sku = item.get("sku")
    if isinstance(sku, dict):
        sku_def = sku.get("def")
        if isinstance(sku_def, dict):
            def_promo = _parse_min_price_value(
                sku_def.get("promotionPrice") or sku_def.get("salePrice")
            )
            def_regular = _parse_min_price_value(
                sku_def.get("price") or sku_def.get("originalPrice")
            )
            if def_promo is not None:
                sale_price = def_promo
                if def_regular is not None and def_regular >= def_promo:
                    orig_price = def_regular
            elif def_regular is not None:
                sale_price = def_regular
                orig_price = _parse_min_price_value(sku_def.get("originalPrice"))

        sku_base = sku.get("base")
        if sale_price is None and isinstance(sku_base, list):
            promo_vals: list[float] = []
            reg_vals: list[float] = []
            for entry in sku_base:
                if not isinstance(entry, dict):
                    continue
                p_val = _parse_min_price_value(
                    entry.get("promotionPrice") or entry.get("salePrice")
                )
                r_val = _parse_min_price_value(entry.get("price") or entry.get("originalPrice"))
                if p_val is not None:
                    promo_vals.append(p_val)
                if r_val is not None:
                    reg_vals.append(r_val)
            if promo_vals:
                sale_price = min(promo_vals)
                if reg_vals and min(reg_vals) >= sale_price:
                    orig_price = min(reg_vals)
            elif reg_vals:
                sale_price = min(reg_vals)

    price_obj = item.get("price")
    if isinstance(price_obj, dict):
        if sale_price is None:
            sale_price = _parse_min_price_value(
                price_obj.get("salePrice") or price_obj.get("promotionPrice")
            )
        if orig_price is None:
            orig_price = _parse_min_price_value(price_obj.get("originalPrice"))

    # Support omkarcloud/aliexpress-scraper `pricing` object
    pricing_obj = (
        item.get("pricing")
        if isinstance(item.get("pricing"), dict)
        else (root.get("pricing") if isinstance(root.get("pricing"), dict) else None)
    )
    if isinstance(pricing_obj, dict):
        if sale_price is None:
            sale_price = _parse_min_price_value(
                pricing_obj.get("sale_price")
                or pricing_obj.get("salePrice")
                or pricing_obj.get("price")
            )
        if orig_price is None:
            orig_price = _parse_min_price_value(
                pricing_obj.get("original_price") or pricing_obj.get("originalPrice")
            )

    # 3. Extract channel prices & store positive rate via flexible container scan
    containers = _collect_nested_dicts(payload)
    for extra in (root, item, seller):
        if isinstance(extra, dict) and extra not in containers:
            containers.append(extra)
    promotions_node = item.get("promotions") or root.get("promotions")
    if isinstance(promotions_node, dict):
        containers.append(promotions_node)
        for sub_key in ("coins", "bundle", "superDeals", "superDeal", "bigSave"):
            sub = promotions_node.get(sub_key)
            if isinstance(sub, dict):
                containers.append(sub)
    for sub_key in ("superDeals", "superDeal", "bigSave"):
        sub = item.get(sub_key)
        if isinstance(sub, dict):
            containers.append(sub)

    extracted = _extract_enrichment_from_dicts(containers)
    if sale_price is None:
        sale_price = extracted["sale_price_usd"]
    if orig_price is None:
        orig_price = extracted["original_price_usd"]

    # Check direct nested dicts for Coins / Bundle / SuperDeals (e.g. promotions.coins.discountPercent)
    coins_pct = extracted["coins_discount_percent"]
    coins_price = extracted["coins_price_usd"]
    coins_node = (
        item.get("coins")
        if isinstance(item.get("coins"), dict)
        else (
            promotions_node.get("coins")
            if isinstance(promotions_node, dict) and isinstance(promotions_node.get("coins"), dict)
            else None
        )
    )
    if isinstance(coins_node, dict):
        if coins_pct is None:
            coins_pct = _parse_percent(
                coins_node.get("discountPercent")
                or coins_node.get("discount")
                or coins_node.get("percent"),
                max_val=95.0,
            )
        if coins_price is None:
            coins_price = _parse_min_price_value(
                coins_node.get("price") or coins_node.get("coinsPrice")
            )

    super_deals_price = extracted["super_deals_price_usd"]
    for sd_parent in (item, promotions_node):
        if super_deals_price is not None or not isinstance(sd_parent, dict):
            continue
        for sd_key in ("superDeals", "superDeal", "bigSave"):
            sd_node = sd_parent.get(sd_key)
            if isinstance(sd_node, dict):
                super_deals_price = _parse_min_price_value(
                    sd_node.get("price") or sd_node.get("salePrice") or sd_node.get("minPrice")
                )
                if super_deals_price is not None:
                    break

    is_bundle = extracted["is_bundle_deal"]
    bundle_price = extracted["bundle_price_usd"]
    bundle_node = (
        item.get("bundle")
        if isinstance(item.get("bundle"), dict)
        else (
            promotions_node.get("bundle")
            if isinstance(promotions_node, dict)
            and isinstance(promotions_node.get("bundle"), dict)
            else None
        )
    )
    if isinstance(bundle_node, dict):
        if bundle_price is None:
            bundle_price = _parse_min_price_value(
                bundle_node.get("bundlePrice") or bundle_node.get("price")
            )
        if is_bundle is None:
            is_bundle = _parse_optional_bool(
                bundle_node.get("isBundle")
                if "isBundle" in bundle_node
                else bundle_node.get("eligible")
            )
            if is_bundle is None and bundle_price is not None:
                is_bundle = True

    effective_base = base_price_usd or sale_price
    if coins_price is None and coins_pct is not None:
        coins_price = compute_coins_price(effective_base, coins_pct)

    # 4. Sales, 5-star product rating, reviews, store name & positive rate
    sales_count = _parse_sales_count(
        item.get("sales")
        or item.get("orders_count")
        or item.get("orders_label")
        or item.get("tradeCount")
        or item.get("ordersCount")
        or item.get("orders")
        or root.get("sales")
        or root.get("orders_count")
    )
    product_score = _parse_star_score(
        item.get("averageStar")
        or item.get("averageStarRate")
        or reviews.get("averageStar")
        or reviews.get("starRating")
        or item.get("rating")
        or root.get("rating")
    )
    review_count = _parse_sales_count(
        reviews.get("count")
        or reviews.get("totalCount")
        or item.get("reviewCount")
        or item.get("reviewsCount")
        or item.get("reviews_count")
        or root.get("reviews_count")
    )

    raw_store_name = (
        seller.get("storeTitle")
        or seller.get("storeName")
        or seller.get("name")
        or item.get("storeName")
    )
    store_name = (
        str(raw_store_name).strip()
        if isinstance(raw_store_name, str) and raw_store_name.strip()
        else None
    )
    store_rate = extracted["store_positive_rate"]
    if store_rate is None and isinstance(seller, dict):
        store_rate = _parse_percent(
            seller.get("positiveRate")
            or seller.get("positive_rate_percent")
            or seller.get("positiveFeedbackRate")
            or seller.get("storePositiveRate")
            or seller.get("rating"),
            max_val=100.0,
        )

    # 5. Algeria (DZ) shipping fee & delivery estimate from DataHub `delivery.shippingList`
    shipping_fee_usd: float | None = None
    delivery_days_text: str | None = None
    ship_from_country: str | None = None

    if isinstance(delivery, dict):
        raw_from = delivery.get("shippingFrom") or delivery.get("shipFrom")
        if isinstance(raw_from, str) and raw_from.strip():
            ship_from_country = raw_from.strip()

        shipping_list = delivery.get("shippingList")
        if isinstance(shipping_list, list) and shipping_list:
            candidates_ship: list[tuple[float, dict[str, Any]]] = []
            for opt in shipping_list:
                if not isinstance(opt, dict):
                    continue
                fee = _parse_shipping_fee(
                    opt.get("shippingFee")
                    if opt.get("shippingFee") is not None
                    else (opt.get("shippingFeeFormat") or opt.get("freight") or opt.get("fee"))
                )
                if fee is not None:
                    candidates_ship.append((fee, opt))
            chosen: dict[str, Any] | None = None
            if candidates_ship:
                candidates_ship.sort(key=lambda pair: pair[0])
                shipping_fee_usd, chosen = candidates_ship[0]
            elif isinstance(shipping_list[0], dict):
                chosen = shipping_list[0]

            if chosen is not None:
                est = chosen.get("estimateDelivery") or chosen.get("deliveryTime")
                if isinstance(est, str) and est.strip():
                    delivery_days_text = est.strip()
                else:
                    d_min = _parse_sales_count(
                        chosen.get("deliveryDayMin") or chosen.get("minDeliveryDays")
                    )
                    d_max = _parse_sales_count(
                        chosen.get("deliveryDayMax") or chosen.get("maxDeliveryDays")
                    )
                    if d_min is not None and d_max is not None:
                        delivery_days_text = f"{d_min}-{d_max}" if d_min != d_max else str(d_min)
                    elif d_max is not None:
                        delivery_days_text = str(d_max)
                if ship_from_country is None:
                    opt_from = chosen.get("shippingFrom") or chosen.get("shipFromCountry")
                    if isinstance(opt_from, str) and opt_from.strip():
                        ship_from_country = opt_from.strip()

    result = EnrichmentResult(
        title=title,
        image_url=image_url,
        sale_price_usd=sale_price,
        original_price_usd=orig_price,
        super_deals_price_usd=super_deals_price,
        coins_discount_percent=coins_pct,
        coins_price_usd=coins_price,
        is_bundle_deal=is_bundle,
        bundle_price_usd=bundle_price,
        sales_count=sales_count,
        product_score=product_score,
        review_count=review_count,
        store_name=store_name,
        store_positive_rate=store_rate,
        shipping_fee_usd=shipping_fee_usd,
        delivery_days_text=delivery_days_text,
        ship_from_country=ship_from_country,
        source=source,
    )
    return result if has_enrichment_data(result) else EnrichmentResult.empty()


def _lookup_first(dicts: list[dict[str, Any]], keys: tuple[str, ...]) -> Any:
    for mapping in dicts:
        for key in keys:
            if key in mapping and mapping[key] is not None:
                return mapping[key]
    return None


def _collect_nested_dicts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Gather root and common nested JSON containers for flexible field extraction."""
    containers: list[dict[str, Any]] = [payload]
    queue: list[dict[str, Any]] = [payload]
    nested_keys = (
        "data",
        "result",
        "item",
        "product",
        "store",
        "seller",
        "storeModule",
        "sellerInfo",
        "storeInfo",
        "coinInfo",
        "coins",
        "coinsModule",
        "coinDiscountInfo",
        "bundle",
        "bundleInfo",
        "bundleDeal",
        "choiceBundle",
        "priceModule",
    )
    visited_ids: set[int] = {id(payload)}
    while queue:
        current = queue.pop(0)
        for key in nested_keys:
            sub = current.get(key)
            if isinstance(sub, dict) and id(sub) not in visited_ids:
                visited_ids.add(id(sub))
                containers.append(sub)
                queue.append(sub)
    return containers


def _extract_balanced_json(
    text: str,
    brace_index: int,
    *,
    max_bytes: int = 512_000,
) -> dict[str, Any] | None:
    """Extract and parse a balanced JSON object starting at *brace_index*."""
    if brace_index < 0 or brace_index >= len(text) or text[brace_index] != "{":
        return None

    depth = 0
    in_string = False
    quote_char = ""
    escaped = False
    end_index: int | None = None

    # Cap scan length to protect memory/CPU on huge minified scripts.
    max_scan = min(len(text), brace_index + max_bytes)
    for idx in range(brace_index, max_scan):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote_char:
                in_string = False
            continue

        if ch in ('"', "'"):
            in_string = True
            quote_char = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end_index = idx + 1
                break

    if end_index is None:
        return None

    raw = text[brace_index:end_index]
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _extract_enrichment_from_dicts(
    containers: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract all deal prices & store trust fields from nested JSON dicts."""
    sale_price = _parse_price(
        _lookup_first(
            containers,
            (
                "sale_price_usd",
                "salePrice",
                "minActivityAmount",
                "activityPrice",
                "formattedActivityPrice",
                "minPrice",
            ),
        )
    )
    original_price = _parse_price(
        _lookup_first(
            containers,
            ("original_price_usd", "originalPrice", "oriMinPrice", "maxAmount", "maxPrice"),
        )
    )
    super_deals_price = _parse_price(
        _lookup_first(
            containers,
            (
                "super_deals_price_usd",
                "superDealsPrice",
                "superDealPrice",
                "super_deal_price",
                "bigSavePrice",
                "big_save_price",
            ),
        )
    )
    coins_pct = _parse_percent(
        _lookup_first(
            containers,
            (
                "coins_discount_percent",
                "coinDiscountPercent",
                "coinDiscount",
                "coinsDiscount",
                "coin_discount",
                "coins_discount",
                "extraCoinDiscount",
                "savePercent",
            ),
        ),
        max_val=95.0,
    )
    coins_price = _parse_price(
        _lookup_first(
            containers,
            ("coins_price_usd", "coinsPrice", "coinPrice", "coins_price", "coin_price"),
        )
    )
    is_bundle = _parse_optional_bool(
        _lookup_first(
            containers,
            ("is_bundle_deal", "isBundleDeal", "bundleDeal", "bundle_deal", "is_bundle"),
        )
    )
    bundle_price = _parse_price(
        _lookup_first(
            containers,
            ("bundle_price_usd", "bundlePrice", "bundle_price", "choiceBundlePrice"),
        )
    )
    store_rate = _parse_percent(
        _lookup_first(
            containers,
            (
                "store_positive_rate",
                "positive_rate_percent",
                "positiveRate",
                "storePositiveRate",
                "sellerPositiveRate",
                "storeRating",
                "store_rating",
                "positive_rate",
            ),
        ),
        max_val=100.0,
    )
    if bundle_price is not None and is_bundle is None:
        is_bundle = True
    return {
        "sale_price_usd": sale_price,
        "original_price_usd": original_price,
        "super_deals_price_usd": super_deals_price,
        "coins_discount_percent": coins_pct,
        "coins_price_usd": coins_price,
        "is_bundle_deal": is_bundle,
        "bundle_price_usd": bundle_price,
        "store_positive_rate": store_rate,
    }


class ThirdPartyApiEnricher:
    """Tier-1 pluggable enricher supporting RapidAPI AliExpress DataHub and custom JSON APIs."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._owns_client = http_client is None
        timeout = max(
            float(settings.enrichment_timeout_seconds),
            float(settings.rapidapi_timeout_seconds),
        )
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            verify=True,
        )

    @property
    def is_rapidapi_datahub(self) -> bool:
        """Return True when dedicated RapidAPI DataHub credentials are configured."""
        if self._settings.rapidapi_key.get_secret_value().strip():
            return True
        host = self._settings.enrichment_api_host.strip().lower()
        base = self._settings.enrichment_api_base_url.strip().lower()
        return bool(
            self._settings.enrichment_api_key.get_secret_value().strip()
            and ("aliexpress-datahub" in host or "aliexpress-datahub" in base)
        )

    @property
    def is_configured(self) -> bool:
        """Return True when either RapidAPI DataHub or a custom Tier-1 API is configured."""
        if self._settings.rapidapi_key.get_secret_value().strip():
            return True
        return bool(
            self._settings.enrichment_api_base_url.strip()
            and self._settings.enrichment_api_key.get_secret_value().strip()
        )

    @property
    def provider_name(self) -> str:
        if self.is_rapidapi_datahub:
            return "rapidapi_datahub"
        if self.is_configured:
            return "custom_api"
        return "none"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def enrich(
        self,
        product_id: str,
        base_price_usd: float | None = None,
        lang: str = "ar",
    ) -> EnrichmentResult:
        if not self.is_configured:
            return EnrichmentResult.empty()

        rapid_key = self._settings.rapidapi_key.get_secret_value().strip()
        if rapid_key:
            rapid_host = (
                self._settings.rapidapi_host.strip() or "aliexpress-datahub.p.rapidapi.com"
            )
            endpoint = self._settings.rapidapi_endpoint.strip().lstrip("/") or "item_detail_2"
            if "aliexpress-scraper-api" in rapid_host.lower():
                if endpoint == "item_detail_2":
                    endpoint = "product"
                url = f"https://{rapid_host}/{endpoint}"
                params = {
                    "product": product_id,
                    "country_code": "US",
                }
                source_name = "rapidapi_scraper"
            else:
                url = f"https://{rapid_host}/{endpoint}"
                params = {
                    "itemId": product_id,
                    "currency": self._settings.default_currency,
                    "region": self._settings.default_country,
                    "locale": _DATAHUB_LOCALE_MAP.get((lang or "ar").strip().lower(), "en_US"),
                }
                source_name = "rapidapi_datahub"
            headers = {
                "Accept": "application/json",
                "X-RapidAPI-Key": rapid_key,
                "X-RapidAPI-Host": rapid_host,
            }
            timeout = self._settings.rapidapi_timeout_seconds
        else:
            base_url = self._settings.enrichment_api_base_url.strip()
            api_key = self._settings.enrichment_api_key.get_secret_value().strip()
            api_host = self._settings.enrichment_api_host.strip()

            headers = {"Accept": "application/json"}
            if api_host:
                headers["X-RapidAPI-Key"] = api_key
                headers["X-RapidAPI-Host"] = api_host
            else:
                headers["Authorization"] = f"Bearer {api_key}"

            if "aliexpress-datahub" in api_host.lower() or "aliexpress-datahub" in base_url.lower():
                url = base_url.format(product_id=product_id) if "{product_id}" in base_url else base_url
                params = {
                    "itemId": product_id,
                    "currency": self._settings.default_currency,
                    "region": self._settings.default_country,
                    "locale": _DATAHUB_LOCALE_MAP.get((lang or "ar").strip().lower(), "en_US"),
                }
                timeout = self._settings.rapidapi_timeout_seconds
                source_name = "rapidapi_datahub"
            else:
                params = {
                    "country": self._settings.default_country,
                    "currency": self._settings.default_currency,
                }
                if "{product_id}" in base_url:
                    url = base_url.format(product_id=product_id)
                else:
                    url = base_url
                    params["product_id"] = product_id
                timeout = self._settings.enrichment_timeout_seconds
                source_name = "third_party_api"

        try:
            response = await self._client.get(
                url,
                params=params,
                headers=headers,
                timeout=timeout,
            )
            if response.status_code != 200:
                logger.warning(
                    "Tier-1 enrichment (%s) returned HTTP %s for product %s",
                    source_name,
                    response.status_code,
                    product_id,
                )
                return EnrichmentResult.empty()

            payload = response.json()
            if not isinstance(payload, dict):
                return EnrichmentResult.empty()
        except Exception as exc:
            logger.warning(
                "Tier-1 enrichment (%s) failed for product %s: %s",
                source_name,
                product_id,
                exc,
            )
            return EnrichmentResult.empty()

        return parse_datahub_payload(payload, base_price_usd=base_price_usd, source=source_name)


def build_wholesale_slugs(title: str | None) -> list[str]:
    """Build up to 2 URL-safe ASCII/alphanumeric wholesale search slugs (5-word, then 8-word)."""
    if not title or not title.strip():
        return []
    cleaned = _AE_TITLE_SUFFIX_RE.sub("", title).strip()
    tokens = _ASCII_TOKEN_RE.findall(cleaned)
    if len(tokens) < 2:
        return []
    slugs: list[str] = []
    for count in (5, 8):
        slug = "-".join(tokens[:count])
        if slug and slug not in slugs:
            slugs.append(slug)
    return slugs


def _parse_init_data_json(html: str) -> dict[str, Any] | None:
    """Extract and parse `window._init_data_ = { data: { ... } }` from wholesale search HTML."""
    for match in _INIT_DATA_START_RE.finditer(html):
        brace_idx = match.end() - 1
        parsed = _extract_balanced_json(html, brace_idx, max_bytes=2_500_000)
        if parsed is not None:
            return parsed
        snippet = html[brace_idx : brace_idx + 256]
        data_match = _RUNPARAMS_DATA_RE.search(snippet)
        if data_match:
            data_brace = brace_idx + data_match.end() - 1
            data_obj = _extract_balanced_json(html, data_brace, max_bytes=2_500_000)
            if data_obj is not None:
                return data_obj
    return None


def _find_exact_wholesale_item(node: Any, product_id: str) -> dict[str, Any] | None:
    """Recursively locate an item dict whose `productId` equals *product_id* exactly."""
    if isinstance(node, dict):
        raw_pid = node.get("productId")
        if raw_pid is not None and str(raw_pid).strip() == product_id and (
            "prices" in node or "title" in node or "trace" in node
        ):
            return node
        for val in node.values():
            found = _find_exact_wholesale_item(val, product_id)
            if found is not None:
                return found
    elif isinstance(node, list):
        for entry in node:
            found = _find_exact_wholesale_item(entry, product_id)
            if found is not None:
                return found
    return None


def _parse_cents_field(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(round(float(str(value).strip())))
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_promo_result_details(raw: Any) -> dict[str, int]:
    """Parse `utLogMap.promotionResultDetails` (`<id>:<type>:<cents>;...`) into `{id: cents}`."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    mapping: dict[str, int] = {}
    for entry in raw.split(";"):
        parts = [p.strip() for p in entry.split(":")]
        if len(parts) >= 3 and parts[0]:
            cents = _parse_cents_field(parts[2])
            if cents is not None:
                mapping[parts[0]] = cents
    return mapping


def parse_wholesale_item(
    item: dict[str, Any],
    base_price_usd: float | None = None,
) -> dict[str, Any]:
    """Extract real regular USD price, Welcome Deal, SuperDeals, Coins %, Choice, shipping, and trust stats."""
    prices = item.get("prices") if isinstance(item.get("prices"), dict) else {}
    sale_node = prices.get("salePrice") if isinstance(prices.get("salePrice"), dict) else {}
    orig_node = prices.get("originalPrice") if isinstance(prices.get("originalPrice"), dict) else {}
    trace = item.get("trace") if isinstance(item.get("trace"), dict) else {}
    ut = trace.get("utLogMap") if isinstance(trace.get("utLogMap"), dict) else {}
    pdp_params = trace.get("pdpParams") if isinstance(trace.get("pdpParams"), dict) else {}
    custom = trace.get("custom") if isinstance(trace.get("custom"), dict) else {}

    # 1. Title & image
    title_node = item.get("title")
    raw_title = (
        title_node.get("displayTitle")
        if isinstance(title_node, dict)
        else (title_node if isinstance(title_node, str) else None)
    )
    title = str(raw_title).strip() if isinstance(raw_title, str) and raw_title.strip() else None

    image_node = item.get("image")
    image_url = _normalize_image_url(
        image_node.get("imgUrl") if isinstance(image_node, dict) else image_node
    )

    # 2. Currency guard: only accept USD prices from wholesale search cards
    sale_currency = str(sale_node.get("currencyCode") or "").strip().upper()
    currency_symbol = str(prices.get("currencySymbol") or "").strip().upper()
    is_usd = sale_currency == "USD" or (not sale_currency and "$" in currency_symbol)

    raw_npi = str(pdp_params.get("pdp_npi") or "")
    decoded_npi = unquote(unquote(raw_npi)) if raw_npi else ""
    npi_sale, npi_orig = (
        extract_pdp_npi_prices(f"https://www.aliexpress.com/item/1.html?pdp_npi={raw_npi}")
        if raw_npi
        else (None, None)
    )
    if not is_usd and npi_sale is not None:
        is_usd = True

    sale_price_usd: float | None = None
    original_price_usd: float | None = None
    welcome_deal_price_usd: float | None = None
    super_deals_price_usd: float | None = None
    is_super_deal: bool | None = None

    pro_tool_code = str(ut.get("pro_tool_code") or "")
    ump_atmospheres = str(ut.get("ump_atmospheres") or "")
    pro_tool_lower = pro_tool_code.lower()
    ump_lower = ump_atmospheres.lower()

    selling_points = item.get("sellingPoints") if isinstance(item.get("sellingPoints"), list) else []
    sp_sources: set[str] = set()
    sp_texts: list[str] = []
    coins_pct: float | None = None

    for sp in selling_points:
        if not isinstance(sp, dict):
            continue
        src = str(sp.get("source") or "").strip()
        if src:
            sp_sources.add(src)
        local_texts: list[str] = []
        tag_content = sp.get("tagContent")
        if isinstance(tag_content, dict) and isinstance(tag_content.get("tagText"), str):
            local_texts.append(_HTML_TAG_RE.sub(" ", tag_content["tagText"]).strip())
        materials = sp.get("materials")
        if isinstance(materials, list):
            for mat in materials:
                if (
                    isinstance(mat, dict)
                    and isinstance(mat.get("value"), str)
                    and str(mat.get("type") or "").upper() in ("", "TEXT")
                ):
                    local_texts.append(_HTML_TAG_RE.sub(" ", mat["value"]).strip())
        combined_local = " ".join(t for t in local_texts if t)
        if combined_local:
            sp_texts.append(combined_local)
            if coins_pct is None:
                cm = _COINS_SELLING_POINT_RE.search(combined_local)
                if cm:
                    coins_pct = _parse_percent(cm.group(1), max_val=95.0)
                elif "coin" in src.lower():
                    pm = _PERCENT_TOKEN_RE.search(combined_local)
                    if pm:
                        coins_pct = _parse_percent(pm.group(1), max_val=95.0)

    if is_usd:
        sale_cents = _parse_cents_field(ut.get("salePriceAmount") or sale_node.get("cent"))
        origin_cents = _parse_cents_field(ut.get("originPriceAmount") or orig_node.get("cent"))
        mocked_sale_cents = _parse_cents_field(ut.get("mockedSalePrice"))

        displayed_sale = (
            round(sale_cents / 100.0, 2)
            if sale_cents is not None
            else (_parse_price(sale_node.get("minPrice")) or npi_sale)
        )
        original_price_usd = (
            round(origin_cents / 100.0, 2)
            if origin_cents is not None
            else (_parse_price(orig_node.get("minPrice")) or npi_orig)
        )

        is_new_user_deal = (
            "m03_new_user" in decoded_npi.lower()
            or "new_user_platform_allowance" in ump_lower
            or "platformitemsubsidy" in pro_tool_lower
            or bool(
                sp_sources
                & {"welcomedeal_test", "welcomedeal_save_atm", "card_new_user_welcomedeal_atm"}
            )
        )

        promo_map = _parse_promo_result_details(ut.get("promotionResultDetails"))
        pis_match = _PIS_ID_RE.search(decoded_npi)
        pis_id = pis_match.group(1) if pis_match else None
        new_user_subsidy_cents = promo_map.get(pis_id, 0) if (is_new_user_deal and pis_id) else 0

        # Compute real regular (existing-user) USD sale price by backing out Welcome Deal subsidy.
        regular_sale: float | None = None
        if mocked_sale_cents is not None:
            regular_sale = round(mocked_sale_cents / 100.0, 2)
        elif sale_cents is not None and new_user_subsidy_cents > 0:
            candidate = round((sale_cents + new_user_subsidy_cents) / 100.0, 2)
            if original_price_usd is None or candidate <= original_price_usd + 0.02:
                regular_sale = candidate
            else:
                regular_sale = displayed_sale
        else:
            regular_sale = displayed_sale

        if regular_sale is not None and original_price_usd is not None and original_price_usd < regular_sale:
            original_price_usd = regular_sale

        sale_price_usd = regular_sale

        if (
            is_new_user_deal
            and displayed_sale is not None
            and regular_sale is not None
            and displayed_sale < regular_sale - 0.01
        ):
            welcome_deal_price_usd = displayed_sale

        if "realsuperdeals" in pro_tool_lower or "real_super_deals" in ump_lower:
            is_super_deal = True
            if regular_sale is not None:
                super_deals_price_usd = regular_sale

    # 3. Choice, Free Shipping DZ, Coins price, 5★ rating, sales, store name
    is_choice: bool | None = None
    if str(ut.get("isChoice") or "").strip().lower() == "true" or "choice_atm" in sp_sources:
        is_choice = True

    shipping_fee_usd: float | None = None
    all_sp_lower = " ".join(sp_texts).lower()
    has_free_ship_source = any(
        "free_shipping" in src.lower() or "freeshipping" in src.lower() for src in sp_sources
    )
    if has_free_ship_source or "free shipping" in all_sp_lower:
        shipping_fee_usd = 0.0

    evaluation = item.get("evaluation") if isinstance(item.get("evaluation"), dict) else {}
    product_score = _parse_star_score(evaluation.get("starRating") or ut.get("star_rating"))

    trade = item.get("trade") if isinstance(item.get("trade"), dict) else {}
    sales_count = _parse_sales_count(ut.get("real_trade_count") or trade.get("tradeDesc"))

    store_name: str | None = None
    store_node = item.get("store")
    if isinstance(store_node, dict):
        raw_sn = store_node.get("storeName") or store_node.get("storeTitle") or store_node.get("name")
        if isinstance(raw_sn, str) and raw_sn.strip():
            store_name = raw_sn.strip()
    if not store_name and isinstance(custom.get("p4pExtendParam"), str):
        try:
            p4p = json.loads(custom["p4pExtendParam"])
            if isinstance(p4p, dict):
                raw_sn = p4p.get("store_name") or p4p.get("storeName")
                if isinstance(raw_sn, str) and raw_sn.strip():
                    store_name = raw_sn.strip()
        except json.JSONDecodeError:
            pass

    effective_base = base_price_usd or sale_price_usd
    coins_price_usd = compute_coins_price(effective_base, coins_pct) if coins_pct is not None else None

    return {
        "title": title,
        "image_url": image_url,
        "sale_price_usd": sale_price_usd,
        "original_price_usd": original_price_usd,
        "welcome_deal_price_usd": welcome_deal_price_usd,
        "super_deals_price_usd": super_deals_price_usd,
        "is_super_deal": is_super_deal,
        "coins_discount_percent": coins_pct,
        "coins_price_usd": coins_price_usd,
        "is_choice": is_choice,
        "shipping_fee_usd": shipping_fee_usd,
        "sales_count": sales_count,
        "product_score": product_score,
        "store_name": store_name,
    }


class DirectPublicMetadataEnricher:
    """Tier-2 enricher reading public AliExpress metadata with anti-bot circuit breaker.

    Combines 3 zero-key public sources (never solving or bypassing CAPTCHAs):
    1. `feedback.aliexpress.com/pc/searchEvaluation.do` (5★ rating & review count; runs even when
       the wholesale/item circuit breaker is open).
    2. `BundleDeals2` SSR (`sourceType=570` `pdp_npi` & `_dida_config_` JSON; runs even on CSR
       item pages or when wholesale circuit is open).
    3. `www.aliexpress.com/w/wholesale-{slug}.html` (`_init_data_.data`, exact `productId` match,
       paced >= 1.2s, max 2 title slugs, protected by anti-bot circuit breaker).
    """

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        wholesale_min_interval: float = _DEFAULT_WHOLESALE_MIN_INTERVAL,
    ) -> None:
        self._settings = settings
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.enrichment_timeout_seconds),
            follow_redirects=False,
            verify=True,
            headers=_PUBLIC_HEADERS,
        )
        self._clock = clock
        self._wholesale_circuit_open_until: float = 0.0
        self._item_circuit_open_until: float = 0.0
        self._wholesale_min_interval = max(0.0, float(wholesale_min_interval))
        self._wholesale_lock = asyncio.Lock()
        self._last_wholesale_at: float | None = None

    @property
    def is_wholesale_circuit_open(self) -> bool:
        """Return True while the `/w/wholesale-*.html` anti-bot cooldown is open."""
        return self._clock() < self._wholesale_circuit_open_until

    @property
    def is_item_circuit_open(self) -> bool:
        """Return True while the legacy `/item/{id}.html` anti-bot cooldown is open."""
        return self._clock() < self._item_circuit_open_until

    @property
    def is_circuit_open(self) -> bool:
        """Return True while either Tier-2 anti-bot cooldown circuit breaker is open."""
        return self.is_wholesale_circuit_open or self.is_item_circuit_open

    @property
    def cooldown_remaining_seconds(self) -> int:
        """Seconds remaining before Tier-2 enrichment retries after a challenge."""
        now = self._clock()
        remaining = max(
            self._wholesale_circuit_open_until - now,
            self._item_circuit_open_until - now,
        )
        return max(0, int(math.ceil(remaining))) if remaining > 0 else 0

    def _trip_circuit(self, reason: str, *, scope: str = "wholesale") -> None:
        cooldown_seconds = max(1.0, float(self._settings.enrichment_cooldown_minutes) * 60.0)
        until = self._clock() + cooldown_seconds
        if scope == "item":
            self._item_circuit_open_until = until
        else:
            self._wholesale_circuit_open_until = until
        logger.warning(
            "Tripped direct enrichment (%s) circuit breaker for %s min (%s)",
            scope,
            self._settings.enrichment_cooldown_minutes,
            reason,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _is_challenge_response(self, response: httpx.Response) -> str | None:
        """Return a reason string if *response* indicates throttling or an anti-bot challenge."""
        if response.status_code in (403, 429):
            return f"HTTP {response.status_code}"

        url_lower = str(response.url).lower()
        location_lower = response.headers.get("location", "").lower()
        for marker in _CHALLENGE_MARKERS:
            if marker in url_lower or marker in location_lower:
                return f"challenge marker in URL/redirect: {marker}"

        body_lower = response.text[:16_000].lower()
        for marker in _CHALLENGE_MARKERS:
            if marker in body_lower:
                return f"challenge marker in body: {marker}"

        return None

    async def _get_clean(
        self,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
        include_usd_cookie: bool = True,
    ) -> httpx.Response:
        """Execute a cookieless HTTP GET that never leaks or accumulates shared jar cookies."""
        req_headers = dict(headers)
        req_headers.pop("Cookie", None)
        req_headers.pop("cookie", None)
        if include_usd_cookie:
            req_headers["Cookie"] = _USD_DZ_COOKIE_HEADER

        if self._owns_client:
            self._client.cookies.clear()
        try:
            if hasattr(self._client, "build_request") and hasattr(self._client, "send"):
                request = self._client.build_request(
                    "GET",
                    url,
                    params=params,
                    headers=req_headers,
                    timeout=self._settings.enrichment_timeout_seconds,
                )
                if not include_usd_cookie:
                    # Strip any cookies httpx auto-merged from an injected/shared client jar.
                    request.headers.pop("cookie", None)
                return await self._client.send(request, follow_redirects=False)

            return await self._client.get(
                url,
                params=params,
                follow_redirects=False,
                headers=req_headers,
                timeout=self._settings.enrichment_timeout_seconds,
            )
        finally:
            if self._owns_client:
                self._client.cookies.clear()

    async def _fetch_public_html(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        circuit_scope: str | None = "wholesale",
        include_usd_cookie: bool = True,
    ) -> str | None:
        """Fetch an allowlisted public AliExpress URL with safe redirect & challenge checks."""
        current_url = url
        effective_headers = headers or _PUBLIC_HEADERS
        for _ in range(3):
            if not is_allowed_fetch_url(current_url):
                return None

            response = await self._get_clean(
                current_url,
                headers=effective_headers,
                include_usd_cookie=include_usd_cookie,
            )

            challenge_reason = self._is_challenge_response(response)
            if challenge_reason is not None:
                if circuit_scope is not None:
                    self._trip_circuit(challenge_reason, scope=circuit_scope)
                return None

            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    return None
                next_url = urljoin(current_url, location.strip())
                if not is_allowed_fetch_url(next_url):
                    return None
                current_url = next_url
                continue

            if response.status_code != 200:
                return None

            return response.text

        return None

    async def _pace_wholesale(self) -> None:
        """Enforce >= 1.2s spacing between wholesale search hits to stay below burst limits."""
        if self._wholesale_min_interval <= 0:
            return
        async with self._wholesale_lock:
            now = self._clock()
            if self._last_wholesale_at is not None:
                wait = self._wholesale_min_interval - (now - self._last_wholesale_at)
                if wait > 0:
                    await asyncio.sleep(wait)
            self._last_wholesale_at = self._clock()

    async def fetch_feedback_rating(self, product_id: str) -> dict[str, Any]:
        """Fetch real 5★ rating, review count, and positive rate from feedback.aliexpress.com.

        Runs even when the wholesale/SSR circuit breaker is open.
        """
        if not product_id.isdigit():
            return {}
        params = {
            "productId": product_id,
            "lang": "en_US",
            "country": self._settings.default_country,
            "page": "1",
            "pageSize": "1",
            "filter": "all",
            "sort": "complex_default",
        }
        try:
            response = await self._get_clean(
                _FEEDBACK_EVAL_URL,
                headers=_JSON_PUBLIC_HEADERS,
                params=params,
                include_usd_cookie=True,
            )
            if response.status_code != 200:
                return {}
            if self._is_challenge_response(response) is not None:
                return {}
            payload = response.json()
            if not isinstance(payload, dict):
                return {}
        except Exception as exc:
            logger.debug("Feedback evaluation fetch skipped for %s: %s", product_id, exc)
            return {}

        data_node = payload.get("data")
        if not isinstance(data_node, dict):
            return {}
        stat = data_node.get("productEvaluationStatistic")
        if not isinstance(stat, dict):
            return {}

        product_score = _parse_star_score(stat.get("evarageStar") or stat.get("averageStar"))
        review_count = _parse_sales_count(
            stat.get("totalValidNum")
            if stat.get("totalValidNum") is not None
            else stat.get("totalNum")
        )
        positive_rate = _parse_percent(stat.get("positiveRate"), max_val=100.0)

        out: dict[str, Any] = {}
        if product_score is not None:
            out["product_score"] = product_score
        if review_count is not None and review_count > 0:
            out["review_count"] = review_count
        if positive_rate is not None:
            out["positive_rate"] = positive_rate
        return out

    @staticmethod
    def _parse_product_html(html: str) -> dict[str, Any]:
        """Parse verified JSON blocks and safe key patterns from public product HTML."""
        containers: list[dict[str, Any]] = []

        # 1. window.runParams = { ... } or window.runParams = { data: { ... } }
        for match in _RUNPARAMS_START_RE.finditer(html):
            brace_idx = match.end() - 1
            parsed = _extract_balanced_json(html, brace_idx)
            if parsed is not None:
                containers.extend(_collect_nested_dicts(parsed))
            else:
                snippet = html[brace_idx : brace_idx + 256]
                data_match = _RUNPARAMS_DATA_RE.search(snippet)
                if data_match:
                    data_brace = brace_idx + data_match.end() - 1
                    data_obj = _extract_balanced_json(html, data_brace)
                    if data_obj is not None:
                        containers.extend(_collect_nested_dicts(data_obj))

        # 2. _dida_config_ / _dida_config_._init_data_
        for match in _DIDA_CONFIG_RE.finditer(html):
            brace_idx = match.end() - 1
            parsed = _extract_balanced_json(html, brace_idx)
            if parsed is not None:
                containers.extend(_collect_nested_dicts(parsed))

        extracted = _extract_enrichment_from_dicts(containers)

        # 3. Targeted fallbacks when values appear inside non-standard JS literals.
        if extracted["store_positive_rate"] is None:
            m = _POSITIVE_RATE_RE.search(html)
            if m:
                extracted["store_positive_rate"] = _parse_percent(m.group(1), max_val=100.0)
        if extracted["coins_discount_percent"] is None:
            m = _COINS_PCT_RE.search(html)
            if m:
                extracted["coins_discount_percent"] = _parse_percent(m.group(1), max_val=95.0)
        if extracted["coins_price_usd"] is None:
            m = _COINS_PRICE_RE.search(html)
            if m:
                extracted["coins_price_usd"] = _parse_price(m.group(1))
        if extracted["super_deals_price_usd"] is None:
            m = _SUPER_DEALS_PRICE_RE.search(html)
            if m:
                extracted["super_deals_price_usd"] = _parse_price(m.group(1))
        if extracted["bundle_price_usd"] is None:
            m = _BUNDLE_PRICE_RE.search(html)
            if m:
                extracted["bundle_price_usd"] = _parse_price(m.group(1))
        if extracted["is_bundle_deal"] is None:
            m = _BUNDLE_FLAG_RE.search(html)
            if m:
                extracted["is_bundle_deal"] = m.group(1).lower() == "true"
            elif extracted["bundle_price_usd"] is not None:
                extracted["is_bundle_deal"] = True

        return extracted

    @staticmethod
    def _parse_bundle_ssr_html(
        html: str,
        product_id: str,
    ) -> tuple[bool | None, float | None, float | None]:
        """Extract `(is_bundle, bundle_price_usd, orig_price_usd)` from BundleDeals2 SSR HTML."""
        if not html:
            return None, None, None

        # 1. Primary live 2026 BundleDeals2 SSR structure: `<a href="//.../item/{id}.html?sourceType=570&...&pdp_npi=...">`
        seen_other_ids: set[str] = set()
        for match in _BUNDLE_CARD_HREF_RE.finditer(html):
            raw_href = match.group(1).replace("&amp;", "&")
            card_pid = match.group(2)
            href_lower = raw_href.lower()
            if "sourcetype=570" not in href_lower and "pdp_npi=" not in href_lower:
                continue
            normalized_href = f"https:{raw_href}" if raw_href.startswith("//") else raw_href
            if card_pid == product_id:
                bundle_sale, bundle_orig = extract_pdp_npi_prices(normalized_href)
                return True, bundle_sale, bundle_orig
            seen_other_ids.add(card_pid)

        # 2. Legacy `_dida_config_` / `runParams` JSON list fallback
        containers: list[dict[str, Any]] = []
        for match in _DIDA_CONFIG_RE.finditer(html):
            obj = _extract_balanced_json(html, match.end() - 1)
            if obj is not None:
                containers.extend(_collect_nested_dicts(obj))
        for match in _RUNPARAMS_START_RE.finditer(html):
            obj = _extract_balanced_json(html, match.end() - 1)
            if obj is not None:
                containers.extend(_collect_nested_dicts(obj))

        saw_product_list = False
        for container in containers:
            for list_key in ("products", "items", "itemList", "productList"):
                items = container.get(list_key)
                if not isinstance(items, list):
                    continue
                saw_product_list = True
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_id = str(
                        item.get("productId")
                        or item.get("itemId")
                        or item.get("product_id")
                        or item.get("id")
                        or ""
                    )
                    if item_id == product_id:
                        price = _parse_price(
                            item.get("bundlePrice")
                            or item.get("bundle_price_usd")
                            or item.get("salePrice")
                            or item.get("price")
                        )
                        orig = _parse_price(item.get("originalPrice") or item.get("oriMinPrice"))
                        return True, price, orig

        if saw_product_list or len(seen_other_ids) >= 5:
            return False, None, None

        # 3. Direct flat dict fallback when SSR payload is a single product dict
        if product_id in html:
            extracted = _extract_enrichment_from_dicts(containers)
            is_bundle = extracted["is_bundle_deal"]
            bundle_price = extracted["bundle_price_usd"]
            if is_bundle is not None or bundle_price is not None:
                return (
                    True if bundle_price is not None and is_bundle is None else is_bundle,
                    bundle_price,
                    extracted["original_price_usd"],
                )

        return None, None, None

    async def fetch_bundle_deal_ssr(
        self,
        product_id: str,
    ) -> tuple[bool | None, float | None, float | None]:
        """Inspect BundleDeals2 SSR for *product_id* even on CSR pages or open wholesale circuit."""
        if not product_id.isdigit():
            return None, None, None
        bundle_url = self._settings.bundle_deals_url_template.format(product_id=product_id)
        try:
            bundle_html = await self._fetch_public_html(
                bundle_url,
                headers=_MOBILE_PUBLIC_HEADERS,
                circuit_scope=None,
                include_usd_cookie=True,
            )
            if not bundle_html:
                return None, None, None
            return self._parse_bundle_ssr_html(bundle_html, product_id)
        except Exception as exc:
            logger.debug("Bundle SSR metadata check skipped for %s: %s", product_id, exc)
            return None, None, None

    async def fetch_wholesale_search_data(
        self,
        product_id: str,
        title_hint: str | None = None,
        base_price_usd: float | None = None,
    ) -> dict[str, Any]:
        """Fetch real USD pricing & promo flags via `/w/wholesale-{slug}.html` exact-ID match.

        Respects the wholesale anti-bot circuit breaker (isolated from `/item/` failures),
        enforces >= 1.2s pacing, and attempts at most 2 title slugs (5-word, then 8-word).
        Never solves or bypasses challenges.
        """
        if self.is_wholesale_circuit_open or not product_id.isdigit():
            return {}

        slugs = build_wholesale_slugs(title_hint)
        if not slugs and not self.is_item_circuit_open:
            # Non-ASCII / Arabic-only or missing title: fall back to English og:title from www.aliexpress.com
            try:
                en_preview = await self.fetch_public_product_preview(product_id, lang="en")
                if en_preview and en_preview.product_title:
                    slugs = build_wholesale_slugs(en_preview.product_title)
            except Exception as exc:
                logger.debug("English og:title fallback skipped for %s: %s", product_id, exc)

        if not slugs:
            return {}

        for slug in slugs[:2]:
            if self.is_wholesale_circuit_open:
                return {}
            await self._pace_wholesale()
            search_url = _WHOLESALE_SEARCH_URL_TEMPLATE.format(slug=slug)
            try:
                html = await self._fetch_public_html(
                    search_url,
                    headers=_PUBLIC_HEADERS,
                    circuit_scope="wholesale",
                    include_usd_cookie=True,
                )
            except Exception as exc:
                logger.debug("Wholesale search failed for %s (%s): %s", product_id, slug, exc)
                return {}

            if not html:
                if self.is_wholesale_circuit_open:
                    return {}
                continue

            init_data = _parse_init_data_json(html)
            if not init_data:
                continue

            matched = _find_exact_wholesale_item(init_data, product_id)
            if matched is not None:
                return parse_wholesale_item(matched, base_price_usd=base_price_usd)

        return {}

    async def enrich(
        self,
        product_id: str,
        base_price_usd: float | None = None,
        product_title_hint: str | None = None,
        skip_item_fetch: bool = False,
    ) -> EnrichmentResult:
        if not product_id.isdigit():
            return EnrichmentResult.empty()

        # 1. Always run unblocked public sources (feedback 5★ rating + BundleDeals2 SSR)
        feedback_data, bundle_tuple = await asyncio.gather(
            self.fetch_feedback_rating(product_id),
            self.fetch_bundle_deal_ssr(product_id),
        )
        ssr_is_bundle, ssr_bundle_price, ssr_bundle_orig = bundle_tuple

        # 2. Run wholesale search (gated ONLY by wholesale breaker) or legacy `/item/` fallback
        #    (gated ONLY by item breaker, and skipped if caller already attempted preview fetch).
        runparams_extracted: dict[str, Any] = {}
        wholesale_data: dict[str, Any] = {}

        if product_title_hint and product_title_hint.strip():
            if not self.is_wholesale_circuit_open:
                wholesale_data = await self.fetch_wholesale_search_data(
                    product_id,
                    title_hint=product_title_hint,
                    base_price_usd=base_price_usd,
                )
        elif not skip_item_fetch and not self.is_item_circuit_open:
            item_url = self._settings.direct_url_template.format(product_id=product_id)
            html: str | None = None
            try:
                html = await self._fetch_public_html(
                    item_url,
                    headers=_PUBLIC_HEADERS,
                    circuit_scope="item",
                    include_usd_cookie=True,
                )
            except Exception as exc:
                logger.debug("Direct enrichment request failed for %s: %s", product_id, exc)

            if html:
                runparams_extracted = self._parse_product_html(html)
                is_csr_shell = "iscsr = true" in html.lower() or "iscsr=true" in html.lower()
                if (
                    is_csr_shell
                    and runparams_extracted.get("sale_price_usd") is None
                    and not self.is_wholesale_circuit_open
                ):
                    preview = self.parse_public_product_preview(html, product_id)
                    og_hint = preview.product_title if preview else None
                    wholesale_data = await self.fetch_wholesale_search_data(
                        product_id,
                        title_hint=og_hint,
                        base_price_usd=base_price_usd,
                    )

        # 3. Merge all sources cleanly without losing verified fields
        sale_price = wholesale_data.get("sale_price_usd") or runparams_extracted.get("sale_price_usd")
        original_price = (
            wholesale_data.get("original_price_usd")
            or runparams_extracted.get("original_price_usd")
            or ssr_bundle_orig
        )
        effective_base = base_price_usd or sale_price

        welcome_deal_price = wholesale_data.get("welcome_deal_price_usd")
        if (
            welcome_deal_price is not None
            and effective_base is not None
            and welcome_deal_price >= effective_base - 0.01
        ):
            welcome_deal_price = None

        super_deals_price = (
            wholesale_data.get("super_deals_price_usd")
            or runparams_extracted.get("super_deals_price_usd")
        )
        is_super_deal = wholesale_data.get("is_super_deal")
        if super_deals_price is not None and is_super_deal is None:
            is_super_deal = True

        coins_pct = (
            wholesale_data.get("coins_discount_percent")
            or runparams_extracted.get("coins_discount_percent")
        )
        coins_price = (
            wholesale_data.get("coins_price_usd")
            or runparams_extracted.get("coins_price_usd")
        )
        if coins_price is None and coins_pct is not None:
            coins_price = compute_coins_price(effective_base, coins_pct)

        is_bundle = ssr_is_bundle if ssr_is_bundle is not None else runparams_extracted.get("is_bundle_deal")
        bundle_price = (
            ssr_bundle_price
            if ssr_bundle_price is not None
            else runparams_extracted.get("bundle_price_usd")
        )

        product_score = (
            feedback_data.get("product_score")
            if feedback_data.get("product_score") is not None
            else wholesale_data.get("product_score")
        )
        review_count = feedback_data.get("review_count")

        result = EnrichmentResult(
            title=wholesale_data.get("title"),
            image_url=wholesale_data.get("image_url"),
            sale_price_usd=sale_price,
            original_price_usd=original_price,
            welcome_deal_price_usd=welcome_deal_price,
            super_deals_price_usd=super_deals_price,
            is_super_deal=is_super_deal,
            coins_discount_percent=coins_pct,
            coins_price_usd=coins_price,
            is_bundle_deal=is_bundle,
            bundle_price_usd=bundle_price,
            is_choice=wholesale_data.get("is_choice"),
            sales_count=wholesale_data.get("sales_count"),
            product_score=product_score,
            review_count=review_count,
            store_name=wholesale_data.get("store_name"),
            store_positive_rate=runparams_extracted.get("store_positive_rate"),
            shipping_fee_usd=wholesale_data.get("shipping_fee_usd"),
            source="direct_public",
        )
        return result if has_enrichment_data(result) else EnrichmentResult.empty()

    @staticmethod
    def parse_public_product_preview(html: str, product_id: str) -> ProductDetail | None:
        """Extract basic product metadata (title, image, optional JSON-LD price) from public HTML."""
        if not html:
            return None

        title: str | None = None
        image_url: str | None = None
        sale_price: float | None = None

        try:
            soup = BeautifulSoup(html, "html.parser")
            og_title = soup.find("meta", property="og:title")
            if og_title and og_title.get("content"):
                title = str(og_title["content"]).strip()
            elif soup.title and soup.title.string:
                title = soup.title.string.strip()

            og_image = soup.find("meta", property="og:image")
            if og_image and og_image.get("content"):
                raw_img = str(og_image["content"]).strip()
                if raw_img.startswith("//"):
                    image_url = f"https:{raw_img}"
                elif raw_img.startswith(("http://", "https://")):
                    image_url = raw_img

            # Optionally extract Product JSON-LD price/title/image if present.
            for script in soup.find_all("script", type="application/ld+json"):
                raw_ld = (script.string or "").strip()
                if not raw_ld:
                    continue
                try:
                    ld_obj = json.loads(raw_ld)
                except json.JSONDecodeError:
                    continue
                entries = ld_obj if isinstance(ld_obj, list) else [ld_obj]
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    if str(entry.get("@type") or "").lower() != "product":
                        continue
                    if not title and entry.get("name"):
                        title = str(entry["name"]).strip()
                    if not image_url and entry.get("image"):
                        ld_img = entry["image"]
                        if isinstance(ld_img, list) and ld_img:
                            ld_img = ld_img[0]
                        if isinstance(ld_img, str) and ld_img.startswith(("http://", "https://")):
                            image_url = ld_img
                    offers = entry.get("offers")
                    if isinstance(offers, dict):
                        currency = str(offers.get("priceCurrency") or "").upper()
                        if currency in ("", "USD"):
                            sale_price = _parse_price(
                                offers.get("price") or offers.get("lowPrice")
                            )
        except Exception:
            logger.debug("BeautifulSoup preview parsing failed for product %s", product_id)
            return None

        if not title:
            return None

        cleaned_title = _AE_TITLE_SUFFIX_RE.sub("", title).strip()
        lowered_title = cleaned_title.lower()
        if (
            not cleaned_title
            or lowered_title in ("aliexpress", "aliexpress.com", "aliexpress.")
            or any(marker in lowered_title for marker in _NOT_FOUND_TITLE_MARKERS)
        ):
            return None

        return ProductDetail(
            product_id=product_id,
            product_title=cleaned_title,
            product_main_image_url=image_url,
            product_detail_url=f"https://www.aliexpress.com/item/{product_id}.html",
            sale_price=sale_price,
            target_sale_price=sale_price,
            target_sale_price_currency="USD",
        )

    async def fetch_public_product_preview(
        self,
        product_id: str,
        lang: str = "ar",
    ) -> ProductDetail | None:
        """Fetch basic OpenGraph/JSON-LD product details for non-affiliate AliExpress items.

        Uses a direct lightweight fetch independent of the wholesale/SSR enrichment circuit breaker
        so a rate-limit on wholesale search never strips titles/images from normal item pages.
        """
        if not product_id.isdigit():
            return None

        norm_lang = (lang or "ar").strip().lower()
        host = _LANG_TO_PUBLIC_HOST.get(norm_lang, "www.aliexpress.com")
        current_url = f"https://{host}/item/{product_id}.html"
        html: str | None = None
        try:
            for _ in range(3):
                if not is_allowed_fetch_url(current_url):
                    return None
                response = await self._get_clean(
                    current_url,
                    headers=_PUBLIC_HEADERS,
                    include_usd_cookie=(norm_lang == "en"),
                )
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        return None
                    next_url = urljoin(current_url, location.strip())
                    if not is_allowed_fetch_url(next_url):
                        return None
                    current_url = next_url
                    continue
                if response.status_code != 200:
                    return None
                if self._is_challenge_response(response) is not None:
                    return None
                html = response.text
                break
        except Exception as exc:
            logger.debug("Public product preview fetch failed for %s: %s", product_id, exc)
            return None

        if not html:
            return None
        return self.parse_public_product_preview(html, product_id)


class CompositeEnricher:
    """Coordinates SQLite cache, runtime toggle, Tier-1 API, and Tier-2 direct metadata."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        http_client: httpx.AsyncClient | None = None,
        tier1: ThirdPartyApiEnricher | None = None,
        tier2: DirectPublicMetadataEnricher | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._tier1 = tier1 or ThirdPartyApiEnricher(settings=settings, http_client=http_client)
        self._tier2 = tier2 or DirectPublicMetadataEnricher(
            settings=settings, http_client=http_client
        )
        self._last_enabled_state: bool = settings.enable_web_enrichment

    @property
    def is_tier1_configured(self) -> bool:
        """Return True when a managed Tier-1 API provider is configured."""
        return self._tier1.is_configured

    async def aclose(self) -> None:
        await self._tier1.aclose()
        await self._tier2.aclose()

    async def _is_tier2_enabled(self) -> bool:
        try:
            override = await self._db.get_setting("enrichment_enabled")
        except Exception:
            override = None

        if override is not None:
            lowered = override.strip().lower()
            if lowered in ("1", "true", "on", "yes"):
                self._last_enabled_state = True
            elif lowered in ("0", "false", "off", "no"):
                self._last_enabled_state = False
            else:
                self._last_enabled_state = self._settings.enable_web_enrichment
        else:
            self._last_enabled_state = self._settings.enable_web_enrichment
        return self._last_enabled_state

    async def enrich(
        self,
        product_id: str,
        base_price_usd: float | None = None,
        force_refresh: bool = False,
        lang: str = "ar",
        product_title_hint: str | None = None,
        skip_item_fetch: bool = False,
    ) -> EnrichmentResult:
        # 1. Check SQLite enrichment cache first (skip returning price-less cache when a new
        #    title hint arrives so bare-link -> shared-text requests upgrade immediately).
        fallback_cached: EnrichmentResult | None = None
        if not force_refresh:
            try:
                cached_json = await self._db.get_cached_enrichment(product_id)
                if cached_json:
                    cached = EnrichmentResult.model_validate_json(cached_json)
                    if (
                        cached.coins_price_usd is None
                        and cached.coins_discount_percent is not None
                    ):
                        computed = compute_coins_price(
                            base_price_usd or cached.sale_price_usd,
                            cached.coins_discount_percent,
                        )
                        if computed is not None:
                            cached = cached.model_copy(update={"coins_price_usd": computed})
                    if (
                        cached.sale_price_usd is None
                        and product_title_hint
                        and product_title_hint.strip()
                    ):
                        fallback_cached = cached
                    else:
                        return cached
            except Exception as exc:
                logger.debug("Enrichment cache read failed for %s: %s", product_id, exc)

        # 2. Check runtime Tier-2 toggle override (keeps status_summary fresh).
        tier2_enabled = await self._is_tier2_enabled()

        # 3. Tier 1: Optional configured RapidAPI DataHub/OmkarCloud or custom enrichment API.
        if self._tier1.is_configured:
            try:
                try:
                    tier1_result = await self._tier1.enrich(
                        product_id, base_price_usd=base_price_usd, lang=lang
                    )
                except TypeError:
                    tier1_result = await self._tier1.enrich(
                        product_id, base_price_usd=base_price_usd
                    )
                if has_enrichment_data(tier1_result):
                    await self._save_cache(product_id, tier1_result)
                    return tier1_result
            except Exception as exc:
                logger.warning("Tier-1 enrichment error for %s: %s", product_id, exc)

        # 4. Tier 2: Direct public enrichment (feedback + BundleDeals2 run even if wholesale circuit
        #    is open; wholesale & item breakers are isolated inside _tier2.enrich).
        if tier2_enabled:
            try:
                try:
                    tier2_result = await self._tier2.enrich(
                        product_id,
                        base_price_usd=base_price_usd,
                        product_title_hint=product_title_hint,
                        skip_item_fetch=skip_item_fetch,
                    )
                except TypeError:
                    try:
                        tier2_result = await self._tier2.enrich(
                            product_id,
                            base_price_usd=base_price_usd,
                            product_title_hint=product_title_hint,
                        )
                    except TypeError:
                        tier2_result = await self._tier2.enrich(
                            product_id, base_price_usd=base_price_usd
                        )
                if has_enrichment_data(tier2_result):
                    await self._save_cache(product_id, tier2_result)
                    return tier2_result
            except Exception as exc:
                logger.warning("Tier-2 enrichment error for %s: %s", product_id, exc)

        return fallback_cached if fallback_cached is not None else EnrichmentResult.empty()

    async def _save_cache(self, product_id: str, result: EnrichmentResult) -> None:
        try:
            await self._db.set_cached_enrichment(
                product_id,
                result.model_dump_json(),
                ttl_minutes=self._settings.enrichment_cache_ttl_minutes,
            )
        except Exception as exc:
            logger.debug("Failed to cache enrichment for %s: %s", product_id, exc)

    async def fetch_public_product_preview(
        self,
        product_id: str,
        lang: str = "ar",
    ) -> ProductDetail | None:
        """Fetch public OpenGraph product preview when official Affiliate API omits the product."""
        try:
            return await self._tier2.fetch_public_product_preview(product_id, lang=lang)
        except Exception as exc:
            logger.debug("Composite public preview failed for %s: %s", product_id, exc)
            return None

    def status_summary(self) -> dict[str, Any]:
        """Return runtime status of Tier-1 configuration, Tier-2 toggle, and circuit breaker."""
        return {
            "tier1_configured": self._tier1.is_configured,
            "tier1_provider": getattr(self._tier1, "provider_name", "custom_api"),
            "tier2_enabled": self._last_enabled_state,
            "circuit_open": self._tier2.is_circuit_open,
            "cooldown_remaining_seconds": self._tier2.cooldown_remaining_seconds,
        }
