"""Service layer exports for AliExpress link resolution, enrichment, Algeria rules, and deals."""

from ae_bot.services.algeria_rules import analyze_algeria_insights
from ae_bot.services.deal_service import DealService, map_api_language
from ae_bot.services.enrichment import (
    CompositeEnricher,
    DirectPublicMetadataEnricher,
    EnrichmentProvider,
    ThirdPartyApiEnricher,
)
from ae_bot.services.link_extractor import (
    LinkExtractor,
    extract_product_id_from_url,
    is_allowed_fetch_url,
)

__all__ = [
    "CompositeEnricher",
    "DealService",
    "DirectPublicMetadataEnricher",
    "EnrichmentProvider",
    "LinkExtractor",
    "ThirdPartyApiEnricher",
    "analyze_algeria_insights",
    "extract_product_id_from_url",
    "is_allowed_fetch_url",
    "map_api_language",
]
