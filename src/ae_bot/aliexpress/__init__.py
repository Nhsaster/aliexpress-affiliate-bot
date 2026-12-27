"""AliExpress IOP/TOP Affiliate API client, signing, and models."""

from ae_bot.aliexpress.client import AliExpressAPIError, AliExpressClient
from ae_bot.aliexpress.models import (
    AffiliateLinks,
    AlgeriaInsights,
    CouponRecord,
    EnrichedProductBundle,
    EnrichmentResult,
    GeneratedLink,
    ProductDetail,
    PromoCodeInfo,
    PromotionItem,
    ShippingInfo,
    SkuDetailResponse,
    SkuInfo,
)
from ae_bot.aliexpress.signing import build_signed_payload, sign_iop_request

__all__ = [
    "AffiliateLinks",
    "AlgeriaInsights",
    "AliExpressAPIError",
    "AliExpressClient",
    "CouponRecord",
    "EnrichedProductBundle",
    "EnrichmentResult",
    "GeneratedLink",
    "ProductDetail",
    "PromoCodeInfo",
    "PromotionItem",
    "ShippingInfo",
    "SkuDetailResponse",
    "SkuInfo",
    "build_signed_payload",
    "sign_iop_request",
]
