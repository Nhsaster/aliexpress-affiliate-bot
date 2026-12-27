"""Algeria-specific deal analysis rules (shipping traps, customs, restricted items, coupons).

Strictly USD-only: zero local currency conversion is performed here.
"""

from __future__ import annotations

import re
from typing import Any

from ae_bot.aliexpress.models import (
    AlgeriaInsights,
    CouponRecord,
    ProductDetail,
    PromotionItem,
    ShippingInfo,
    SkuDetailResponse,
    SkuInfo,
)
from ae_bot.config import Settings

HIGH_SHIPPING_PRICE_RATIO = 0.35
NEAR_COUPON_THRESHOLD_RATIO = 0.85

_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)")

# High-seizure / restricted items for Algerian customs (canonical_label, compiled_pattern).
_RESTRICTED_KEYWORD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Drones / quadcopters / UAVs
    ("drone", re.compile(r"(?<![A-Za-z0-9])drones?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("quadcopter", re.compile(r"(?<![A-Za-z0-9])quadcopters?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("uav", re.compile(r"(?<![A-Za-z0-9])uavs?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("درون", re.compile(r"(?<!\w)(?:ال)?درون(?!\w)")),
    # Walkie-talkies / two-way radio transceivers
    ("walkie talkie", re.compile(r"(?<![A-Za-z0-9])walkie\s+talkies?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("walkie-talkie", re.compile(r"(?<![A-Za-z0-9])walkie-talkies?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("baofeng", re.compile(r"(?<![A-Za-z0-9])baofeng(?![A-Za-z0-9])", re.IGNORECASE)),
    ("transceiver", re.compile(r"(?<![A-Za-z0-9])transceivers?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("two-way radio", re.compile(r"(?<![A-Za-z0-9])two[-\s]way\s+radios?(?![A-Za-z0-9])", re.IGNORECASE)),
    # Avoid false positives on normal wireless consumer tech (Wi-Fi/Bluetooth/ESP32/mouse/chargers)
    # while still catching Arabic walkie-talkie / radio transceiver listings.
    (
        "جهاز لاسلكي",
        re.compile(
            r"(?<!\w)(?:جهاز\s+(?:اتصال\s+)?لاسلكي|راديو\s+لاسلكي|توكي\s+ووكي)(?!\w)"
        ),
    ),
    # Hidden / spy cameras
    ("spy camera", re.compile(r"(?<![A-Za-z0-9])spy\s+cameras?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("hidden camera", re.compile(r"(?<![A-Za-z0-9])hidden\s+cameras?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("mini spy", re.compile(r"(?<![A-Za-z0-9])mini\s+spy(?![A-Za-z0-9])", re.IGNORECASE)),
    ("كاميرا تجسس", re.compile(r"(?<!\w)كاميرا\s+تجسس(?!\w)")),
    ("كاميرا مخفية", re.compile(r"(?<!\w)كاميرا\s+مخفية(?!\w)")),
    # GPS trackers
    ("gps tracker", re.compile(r"(?<![A-Za-z0-9])gps\s+trackers?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("car tracker", re.compile(r"(?<![A-Za-z0-9])car\s+trackers?(?![A-Za-z0-9])", re.IGNORECASE)),
    ("جهاز تتبع", re.compile(r"(?<!\w)جهاز\s+تتبع(?!\w)")),
    # Camera / spy glasses
    ("camera glasses", re.compile(r"(?<![A-Za-z0-9])camera\s+glasses(?![A-Za-z0-9])", re.IGNORECASE)),
    ("spy glasses", re.compile(r"(?<![A-Za-z0-9])spy\s+glasses(?![A-Za-z0-9])", re.IGNORECASE)),
    ("نظارات بكاميرا", re.compile(r"(?<!\w)نظارات\s+بكاميرا(?!\w)")),
)


def _parse_float(value: Any) -> float | None:
    """Safely parse a non-negative float from numbers or currency-prefixed strings."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        match = _NUMBER_RE.search(text)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return None
    return None


def _format_delivery_days(
    delivery_days: Any,
    min_days: int | None,
    max_days: int | None,
) -> str | None:
    """Build a concise delivery timeframe string from raw or min/max day values."""
    if delivery_days is not None:
        cleaned = str(delivery_days).strip()
        if cleaned:
            return cleaned
    if min_days is not None and max_days is not None:
        if min_days == max_days:
            return str(min_days)
        return f"{min_days}-{max_days}"
    if min_days is not None:
        return str(min_days)
    if max_days is not None:
        return str(max_days)
    return None


def _resolve_shipping_details(
    shipping: ShippingInfo | None,
    sku_detail: SkuDetailResponse | None,
) -> tuple[float | None, str | None, str | None]:
    """Resolve (shipping_fee_usd, delivery_days_text, ship_from_country) from shipping or SKUs."""
    fee: float | None = None
    delivery_text: str | None = None
    ship_from: str | None = None

    if shipping is not None:
        parsed_fee = _parse_float(shipping.shipping_fee)
        if parsed_fee is not None and parsed_fee >= 0:
            fee = round(parsed_fee, 2)
        delivery_text = _format_delivery_days(
            shipping.delivery_days,
            shipping.min_delivery_days,
            shipping.max_delivery_days,
        )
        if shipping.ship_from_country:
            ship_from = str(shipping.ship_from_country).strip() or None

    skus: list[SkuInfo] = sku_detail.skus if (sku_detail and sku_detail.skus) else []
    if skus:
        priced_skus: list[tuple[float, SkuInfo]] = []
        for sku in skus:
            sku_fee = _parse_float(sku.shipping_fees)
            if sku_fee is not None and sku_fee >= 0:
                priced_skus.append((sku_fee, sku))

        cheapest_sku: SkuInfo | None = None
        if priced_skus:
            priced_skus.sort(key=lambda pair: pair[0])
            cheapest_fee, cheapest_sku = priced_skus[0]
            if fee is None:
                fee = round(cheapest_fee, 2)

        # Prefer delivery/origin metadata from the cheapest-shipping SKU, then any SKU.
        ordered_skus = ([cheapest_sku] if cheapest_sku else []) + [
            s for s in skus if s is not cheapest_sku
        ]
        for sku in ordered_skus:
            if delivery_text is None:
                delivery_text = _format_delivery_days(
                    sku.delivery_days,
                    sku.min_delivery_days,
                    sku.max_delivery_days,
                )
            if ship_from is None and sku.ship_from_country:
                ship_from = str(sku.ship_from_country).strip() or None
            if delivery_text is not None and ship_from is not None:
                break

    return fee, delivery_text, ship_from


def _find_restricted_keywords(
    product: ProductDetail,
    sku_detail: SkuDetailResponse | None,
) -> list[str]:
    """Check product titles and categories for high-seizure Algerian customs keywords."""
    parts: list[str] = [
        product.product_title or "",
        product.first_level_category_name or "",
        product.second_level_category_name or "",
    ]
    if sku_detail is not None:
        if sku_detail.title:
            parts.append(sku_detail.title)
        if sku_detail.en_title:
            parts.append(sku_detail.en_title)

    haystack = " ".join(p for p in parts if p)
    if not haystack:
        return []

    matched: list[str] = []
    for label, pattern in _RESTRICTED_KEYWORD_PATTERNS:
        if pattern.search(haystack):
            matched.append(label)
    return matched


def _collect_and_match_coupons(
    product: ProductDetail,
    promotions: list[PromotionItem],
    admin_coupons: list[CouponRecord],
    effective_price_usd: float | None,
) -> list[CouponRecord]:
    """Combine official and admin USD coupons, deduplicate by code, filter and sort."""
    deduped: dict[str, CouponRecord] = {}

    def _register(record: CouponRecord) -> None:
        code_clean = record.code.strip()
        if not code_clean or not record.active:
            return
        key = code_clean.upper()
        normalized = record.model_copy(
            update={
                "code": code_clean,
                "discount_usd": round(max(0.0, float(record.discount_usd)), 2),
                "min_spend_usd": round(max(0.0, float(record.min_spend_usd)), 2),
            }
        )
        existing = deduped.get(key)
        if existing is None or normalized.discount_usd > existing.discount_usd:
            deduped[key] = normalized

    # 1. Official product promo_code_info
    promo = product.promo_code_info
    if promo and promo.promo_code and promo.promo_code.strip():
        discount = _parse_float(promo.code_value) or 0.0
        min_spend = _parse_float(promo.code_mini_spend) or 0.0
        if discount > 0:
            _register(
                CouponRecord(
                    code=promo.promo_code.strip(),
                    discount_usd=discount,
                    min_spend_usd=min_spend,
                    label=promo.code_campaigntype or "AliExpress Promo",
                    active=True,
                )
            )

    # 2. Official promotions endpoint items
    for item in promotions:
        code = (item.generic_redemption_code or "").strip()
        discount = _parse_float(item.money_off_amount)
        min_spend = _parse_float(item.minimum_purchase_amount) or 0.0

        if not code and (discount is None or discount <= 0):
            continue

        resolved_discount = discount if (discount is not None and discount > 0) else 0.0
        resolved_code = code or (item.offer_type or "STORE_PROMO").strip().upper()
        label = (item.long_title or item.offer_type or "AliExpress Promotion").strip()
        _register(
            CouponRecord(
                code=resolved_code,
                discount_usd=resolved_discount,
                min_spend_usd=min_spend,
                label=label,
                active=True,
            )
        )

    # 3. Active admin Algeria USD coupons
    for coupon in admin_coupons:
        if coupon.active:
            _register(coupon)

    all_coupons = list(deduped.values())
    if not all_coupons:
        return []

    if effective_price_usd is not None and effective_price_usd > 0:
        qualifying = [c for c in all_coupons if effective_price_usd >= c.min_spend_usd]
        if qualifying:
            selected = qualifying
        else:
            # Show coupons within 15% of their min_spend threshold if none currently qualify.
            selected = [
                c
                for c in all_coupons
                if c.min_spend_usd > 0
                and effective_price_usd >= (c.min_spend_usd * NEAR_COUPON_THRESHOLD_RATIO)
            ]
    else:
        selected = all_coupons

    selected.sort(key=lambda c: (-c.discount_usd, c.min_spend_usd, c.code))
    return selected


def analyze_algeria_insights(
    product: ProductDetail,
    sku_detail: SkuDetailResponse | None,
    shipping: ShippingInfo | None,
    promotions: list[PromotionItem],
    admin_coupons: list[CouponRecord],
    settings: Settings,
) -> AlgeriaInsights:
    """Compute Algeria-focused shipping, customs, restricted-item, and USD coupon insights."""
    effective_price = product.effective_price_usd

    shipping_fee_usd, delivery_days_text, ship_from_country = _resolve_shipping_details(
        shipping=shipping,
        sku_detail=sku_detail,
    )

    is_free_shipping: bool | None = (
        shipping_fee_usd == 0.0 if shipping_fee_usd is not None else None
    )

    is_high_shipping_trap = False
    if shipping_fee_usd is not None and shipping_fee_usd > 0:
        exceeds_flat_threshold = shipping_fee_usd >= settings.high_shipping_warning_usd
        exceeds_price_ratio = (
            effective_price is not None
            and effective_price > 0
            and (shipping_fee_usd / effective_price) >= HIGH_SHIPPING_PRICE_RATIO
        )
        is_high_shipping_trap = exceeds_flat_threshold or exceeds_price_ratio

    total_usd = (effective_price or 0.0) + (shipping_fee_usd or 0.0)
    customs_warning = total_usd >= settings.customs_warning_usd

    restricted_keywords_matched = _find_restricted_keywords(
        product=product,
        sku_detail=sku_detail,
    )

    matched_coupons = _collect_and_match_coupons(
        product=product,
        promotions=promotions,
        admin_coupons=admin_coupons,
        effective_price_usd=effective_price,
    )

    return AlgeriaInsights(
        shipping_fee_usd=shipping_fee_usd,
        is_free_shipping=is_free_shipping,
        is_high_shipping_trap=is_high_shipping_trap,
        delivery_days_text=delivery_days_text,
        ship_from_country=ship_from_country,
        customs_warning=customs_warning,
        restricted_keywords_matched=restricted_keywords_matched,
        matched_coupons=matched_coupons,
    )
