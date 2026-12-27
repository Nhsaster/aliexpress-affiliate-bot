from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

_NUMBER_RE = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?")


def _parse_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def _parse_int(value: Any) -> int | None:
    parsed = _parse_float(value)
    if parsed is None:
        return None
    return int(round(parsed))


def _parse_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _unwrap_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    if isinstance(value, dict):
        for nested in value.values():
            if isinstance(nested, list):
                return [str(v).strip() for v in nested if v is not None and str(v).strip()]
        return []
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


class PromoCodeInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    promo_code: str | None = None
    code_campaigntype: str | None = None
    code_value: str | None = None
    code_availabletime_start: str | None = None
    code_availabletime_end: str | None = None
    code_mini_spend: str | None = None
    code_quantity: str | None = None
    code_promotionurl: str | None = None


class ProductDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    product_id: str
    sku_id: str | None = None
    product_title: str = ""
    product_main_image_url: str | None = None
    product_small_image_urls: list[str] = Field(default_factory=list)
    product_video_url: str | None = None
    product_detail_url: str | None = None
    promotion_link: str | None = None
    sale_price: float | None = None
    sale_price_currency: str | None = None
    target_sale_price: float | None = None
    target_sale_price_currency: str = "USD"
    app_sale_price: float | None = None
    app_sale_price_currency: str | None = None
    target_app_sale_price: float | None = None
    target_app_sale_price_currency: str | None = None
    original_price: float | None = None
    original_price_currency: str | None = None
    target_original_price: float | None = None
    target_original_price_currency: str | None = None
    discount: str | None = None
    tax_rate: str | None = None
    evaluate_rate: str | None = None
    lastest_volume: int | None = None
    shop_id: str | None = None
    shop_name: str | None = None
    shop_url: str | None = None
    commission_rate: str | None = None
    hot_product_commission_rate: str | None = None
    platform_product_type: str | None = None
    first_level_category_name: str | None = None
    second_level_category_name: str | None = None
    promo_code_info: PromoCodeInfo | None = None

    @field_validator("product_id", mode="before")
    @classmethod
    def _coerce_product_id(cls, value: Any) -> str:
        return str(value).strip()

    @field_validator("sku_id", "shop_id", mode="before")
    @classmethod
    def _coerce_optional_ids(cls, value: Any) -> str | None:
        return _parse_optional_str(value)

    @field_validator("product_title", mode="before")
    @classmethod
    def _coerce_title(cls, value: Any) -> str:
        return "" if value is None else str(value).strip()

    @field_validator("target_sale_price_currency", mode="before")
    @classmethod
    def _coerce_currency(cls, value: Any) -> str:
        cleaned = _parse_optional_str(value)
        return cleaned if cleaned else "USD"

    @field_validator("product_small_image_urls", mode="before")
    @classmethod
    def _coerce_small_images(cls, value: Any) -> list[str]:
        return _unwrap_str_list(value)

    @field_validator(
        "sale_price",
        "target_sale_price",
        "app_sale_price",
        "target_app_sale_price",
        "original_price",
        "target_original_price",
        mode="before",
    )
    @classmethod
    def _coerce_prices(cls, value: Any) -> float | None:
        return _parse_float(value)

    @field_validator("lastest_volume", mode="before")
    @classmethod
    def _coerce_volume(cls, value: Any) -> int | None:
        return _parse_int(value)

    @field_validator("promo_code_info", mode="before")
    @classmethod
    def _coerce_promo_code_info(cls, value: Any) -> Any:
        if value is None or value == "" or value == {}:
            return None
        return value

    @property
    def effective_price_usd(self) -> float | None:
        target_app = self.target_app_sale_price
        target_sale = self.target_sale_price
        target_app_is_usd = (
            self.target_app_sale_price_currency or self.target_sale_price_currency or "USD"
        ).strip().upper() == "USD"
        target_sale_is_usd = (self.target_sale_price_currency or "USD").strip().upper() == "USD"

        if (
            target_app is not None
            and target_app > 0
            and target_app_is_usd
            and (
                target_sale is None
                or target_sale <= 0
                or not target_sale_is_usd
                or target_app < target_sale
            )
        ):
            return target_app
        if target_sale is not None and target_sale > 0 and target_sale_is_usd:
            return target_sale

        # Fall back to raw sale_price / app_sale_price ONLY when currency is USD or unspecified
        # (never leak seller CNY prices such as 24.58 CNY as USD).
        raw_sale_currency = (
            self.sale_price_currency or self.original_price_currency or "USD"
        ).strip().upper()
        if self.sale_price is not None and self.sale_price > 0 and raw_sale_currency == "USD":
            return self.sale_price

        raw_app_currency = (
            self.app_sale_price_currency
            or self.sale_price_currency
            or self.original_price_currency
            or "USD"
        ).strip().upper()
        if self.app_sale_price is not None and self.app_sale_price > 0 and raw_app_currency == "USD":
            return self.app_sale_price
        return None

    @property
    def original_price_usd(self) -> float | None:
        target_orig_is_usd = (
            self.target_original_price_currency or self.target_sale_price_currency or "USD"
        ).strip().upper() == "USD"
        if self.target_original_price is not None and self.target_original_price > 0 and target_orig_is_usd:
            return self.target_original_price
        raw_orig_currency = (self.original_price_currency or "USD").strip().upper()
        if self.original_price is not None and self.original_price > 0 and raw_orig_currency == "USD":
            return self.original_price
        return None

    @property
    def discount_percent(self) -> int | None:
        if self.discount:
            parsed = _parse_int(self.discount)
            if parsed is not None and 0 < parsed < 100:
                return parsed
        effective = self.effective_price_usd
        original = self.original_price_usd
        if effective is not None and original is not None and original > effective > 0:
            pct = round((1.0 - (effective / original)) * 100)
            if 0 < pct < 100:
                return pct
        return None


class GeneratedLink(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_value: str
    promotion_link: str | None = None
    message: str | None = None

    @field_validator("promotion_link", "message", mode="before")
    @classmethod
    def _coerce_empty_str(cls, value: Any) -> str | None:
        return _parse_optional_str(value)


class SkuInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sku_id: str | None = None
    color: str | None = None
    size: str | None = None
    price_with_tax: float | None = None
    sale_price_with_tax: float | None = None
    currency: str = "USD"
    shipping_fees: float | None = None
    ship_from_country: str | None = None
    delivery_days: str | None = None
    min_delivery_days: int | None = None
    max_delivery_days: int | None = None

    @field_validator("sku_id", mode="before")
    @classmethod
    def _coerce_sku_id(cls, value: Any) -> str | None:
        return _parse_optional_str(value)

    @field_validator("currency", mode="before")
    @classmethod
    def _coerce_currency(cls, value: Any) -> str:
        cleaned = _parse_optional_str(value)
        return cleaned if cleaned else "USD"

    @field_validator("price_with_tax", "sale_price_with_tax", "shipping_fees", mode="before")
    @classmethod
    def _coerce_floats(cls, value: Any) -> float | None:
        return _parse_float(value)

    @field_validator("min_delivery_days", "max_delivery_days", mode="before")
    @classmethod
    def _coerce_days(cls, value: Any) -> int | None:
        return _parse_int(value)


class SkuDetailResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    product_id: str
    title: str | None = None
    en_title: str | None = None
    image_link: str | None = None
    store_name: str | None = None
    product_score: float | None = None
    review_number: int | None = None
    order_number: int | None = None
    skus: list[SkuInfo] = Field(default_factory=list)

    @field_validator("product_id", mode="before")
    @classmethod
    def _coerce_product_id(cls, value: Any) -> str:
        return str(value).strip()

    @field_validator("product_score", mode="before")
    @classmethod
    def _coerce_score(cls, value: Any) -> float | None:
        return _parse_float(value)

    @field_validator("review_number", "order_number", mode="before")
    @classmethod
    def _coerce_counts(cls, value: Any) -> int | None:
        return _parse_int(value)


class ShippingInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    shipping_fee: float | None = None
    ship_from_country: str | None = None
    delivery_days: str | None = None
    min_delivery_days: int | None = None
    max_delivery_days: int | None = None

    @field_validator("shipping_fee", mode="before")
    @classmethod
    def _coerce_fee(cls, value: Any) -> float | None:
        return _parse_float(value)

    @field_validator("min_delivery_days", "max_delivery_days", mode="before")
    @classmethod
    def _coerce_days(cls, value: Any) -> int | None:
        return _parse_int(value)


class PromotionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    offer_type: str | None = None
    coupon_value_type: str | None = None
    money_off_amount: float | None = None
    minimum_purchase_amount: float | None = None
    generic_redemption_code: str | None = None
    redemption_channel: str | None = None
    long_title: str | None = None
    promotion_effective_dates: str | None = None

    @field_validator("money_off_amount", "minimum_purchase_amount", mode="before")
    @classmethod
    def _coerce_amounts(cls, value: Any) -> float | None:
        return _parse_float(value)


class AffiliateLinks(BaseModel):
    model_config = ConfigDict(extra="ignore")

    direct: str | None = None
    coins_direct: str | None = None
    coins_hub: str | None = None
    bundle_deals: str | None = None
    super_deals: str | None = None
    is_monetized: bool = False


class EnrichmentResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str | None = None
    image_url: str | None = None
    sale_price_usd: float | None = None
    original_price_usd: float | None = None
    welcome_deal_price_usd: float | None = None
    super_deals_price_usd: float | None = None
    is_super_deal: bool | None = None
    coins_discount_percent: float | None = None
    coins_price_usd: float | None = None
    is_bundle_deal: bool | None = None
    bundle_price_usd: float | None = None
    is_choice: bool | None = None
    sales_count: int | None = None
    product_score: float | None = None
    review_count: int | None = None
    store_name: str | None = None
    store_positive_rate: float | None = None
    shipping_fee_usd: float | None = None
    delivery_days_text: str | None = None
    ship_from_country: str | None = None
    source: str = "none"

    @classmethod
    def empty(cls) -> EnrichmentResult:
        return cls()


class CouponRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str
    discount_usd: float
    min_spend_usd: float
    label: str = ""
    active: bool = True


class AlgeriaInsights(BaseModel):
    model_config = ConfigDict(extra="ignore")

    shipping_fee_usd: float | None = None
    is_free_shipping: bool | None = None
    is_high_shipping_trap: bool = False
    delivery_days_text: str | None = None
    ship_from_country: str | None = None
    customs_warning: bool = False
    restricted_keywords_matched: list[str] = Field(default_factory=list)
    matched_coupons: list[CouponRecord] = Field(default_factory=list)


class EnrichedProductBundle(BaseModel):
    model_config = ConfigDict(extra="ignore")

    product_id: str
    product: ProductDetail
    links: AffiliateLinks
    sku_detail: SkuDetailResponse | None = None
    shipping: ShippingInfo | None = None
    promotions: list[PromotionItem] = Field(default_factory=list)
    enrichment: EnrichmentResult = Field(default_factory=EnrichmentResult.empty)
    algeria: AlgeriaInsights = Field(default_factory=AlgeriaInsights)
    similar_products: list[ProductDetail] = Field(default_factory=list)
    from_cache: bool = False
