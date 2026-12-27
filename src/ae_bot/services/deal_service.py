"""Core deal orchestration service combining AliExpress APIs, enrichment, and Algeria rules."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from ae_bot.aliexpress.client import AliExpressClient
from ae_bot.aliexpress.models import (
    AffiliateLinks,
    EnrichedProductBundle,
    EnrichmentResult,
    GeneratedLink,
    ProductDetail,
    ShippingInfo,
    SkuDetailResponse,
)
from ae_bot.config import Settings
from ae_bot.services.algeria_rules import analyze_algeria_insights
from ae_bot.services.enrichment import (
    CompositeEnricher,
    build_wholesale_slugs,
    compute_coins_price,
)
from ae_bot.services.link_extractor import (
    extract_pdp_npi_prices,
    extract_title_hint_from_message_text,
)
from ae_bot.storage.database import Database

logger = logging.getLogger(__name__)

_NON_ASCII_RE = re.compile(r"[^\x00-\x7F]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def _needs_english_title_hint(title: str | None, api_lang: str) -> bool:
    """Return True when a localized title needs an official English title for wholesale slugs."""
    if not title or not title.strip():
        return True
    if _NON_ASCII_RE.search(title):
        return True
    if api_lang == "FR":
        return True
    return api_lang != "EN" and len(_ASCII_WORD_RE.findall(title)) < 4

_LANG_TO_API: dict[str, str] = {
    "ar": "AR",
    "dz": "AR",
    "fr": "FR",
}

PRODUCT_CACHE_TTL_MINUTES = 15


def map_api_language(lang: str) -> str:
    """Map bot locale (`ar`, `dz`, `fr`) to AliExpress API `target_language`."""
    return _LANG_TO_API.get((lang or "ar").strip().lower(), "AR")


def _parse_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _sku_has_shipping_fee(sku_detail: SkuDetailResponse | None) -> bool:
    if not sku_detail or not sku_detail.skus:
        return False
    for sku in sku_detail.skus:
        fee = _parse_optional_float(sku.shipping_fees)
        if fee is not None and fee >= 0:
            return True
    return False


def _fallback_product_from_sku(
    product_id: str,
    sku_detail: SkuDetailResponse,
) -> ProductDetail:
    """Construct a minimal ProductDetail when `productdetail.get` fails or returns empty."""
    best_sku = None
    best_price: float | None = None
    best_original: float | None = None

    for sku in sku_detail.skus:
        sale = _parse_optional_float(sku.sale_price_with_tax)
        orig = _parse_optional_float(sku.price_with_tax)
        effective = sale if (sale is not None and sale > 0) else orig
        if effective is not None and effective > 0:
            if best_price is None or effective < best_price:
                best_price = effective
                best_original = orig if (orig is not None and orig > 0) else effective
                best_sku = sku
        elif best_sku is None:
            best_sku = sku

    return ProductDetail(
        product_id=sku_detail.product_id or product_id,
        sku_id=best_sku.sku_id if best_sku else None,
        product_title=sku_detail.title or sku_detail.en_title or f"AliExpress Product {product_id}",
        product_main_image_url=sku_detail.image_link,
        sale_price=best_price,
        target_sale_price=best_price,
        target_sale_price_currency="USD",
        original_price=best_original,
        target_original_price=best_original,
        lastest_volume=sku_detail.order_number,
        shop_name=sku_detail.store_name,
    )


def _is_method_denied(client: Any, method: str) -> bool:
    """Return True if *client*'s class defines `is_method_permission_denied` and it returns True."""
    fn = getattr(type(client), "is_method_permission_denied", None)
    if not callable(fn):
        return False
    return fn(client, method) is True


def _extract_promo_link(
    generated: dict[str, GeneratedLink],
    source_url: str,
) -> str | None:
    item = generated.get(source_url)
    if item is None or not item.promotion_link:
        return None
    cleaned = item.promotion_link.strip()
    return cleaned or None


class DealService:
    """Builds enriched, Algeria-ready AliExpress affiliate deal bundles."""

    def __init__(
        self,
        settings: Settings,
        api_client: AliExpressClient,
        db: Database,
        enricher: CompositeEnricher,
    ) -> None:
        self._settings = settings
        self._api_client = api_client
        self._db = db
        self._enricher = enricher

    async def get_tracking_id(self) -> str:
        """Return runtime DB override for tracking_id or fall back to Settings."""
        try:
            override = await self._db.get_setting("tracking_id")
            if override and override.strip():
                return override.strip()
        except Exception as exc:
            logger.debug("Failed reading tracking_id override from DB: %s", exc)
        return self._settings.aliexpress_tracking_id

    async def build_deal(
        self,
        product_id: str,
        lang: str = "ar",
        force_refresh: bool = False,
        *,
        hint_sale_price_usd: float | None = None,
        hint_original_price_usd: float | None = None,
        message_text: str | None = None,
    ) -> EnrichedProductBundle | None:
        """Fetch product details, affiliate deep links, enrichment, and Algeria insights."""
        normalized_lang = (lang or "ar").strip().lower()
        cache_key = f"{product_id}:{normalized_lang}"
        msg_title_hint = extract_title_hint_from_message_text(message_text)

        # 1. Serve from product cache unless forced refresh or new hints improve a price-less entry.
        if not force_refresh:
            try:
                cached_json = await self._db.get_cached_product(cache_key)
                if cached_json:
                    cached_bundle = EnrichedProductBundle.model_validate_json(cached_json)
                    if not (
                        cached_bundle.product.effective_price_usd is None
                        and (hint_sale_price_usd is not None or msg_title_hint is not None)
                    ):
                        return cached_bundle.model_copy(update={"from_cache": True})
            except Exception as exc:
                logger.warning("Failed to deserialize cached deal for %s: %s", cache_key, exc)

        tracking_id = await self.get_tracking_id()
        api_lang = map_api_language(normalized_lang)
        country = self._settings.default_country
        currency = self._settings.default_currency

        # 2. Build the 5 AliExpress deep-link URLs from configured templates.
        raw_direct = self._settings.direct_url_template.format(product_id=product_id)
        raw_coins_direct = self._settings.coins_direct_url_template.format(product_id=product_id)
        raw_coins_hub = self._settings.coins_hub_url_template.format(product_id=product_id)
        raw_bundle_deals = self._settings.bundle_deals_url_template.format(product_id=product_id)
        raw_super_deals = self._settings.super_deals_url_template.format(product_id=product_id)
        source_urls = [
            raw_direct,
            raw_coins_direct,
            raw_coins_hub,
            raw_bundle_deals,
            raw_super_deals,
        ]

        async def _call_enrich(
            base_price: float | None = None,
            title_hint: str | None = None,
            skip_item_fetch: bool = False,
        ) -> EnrichmentResult:
            try:
                return await self._enricher.enrich(
                    product_id,
                    base_price_usd=base_price,
                    force_refresh=force_refresh,
                    lang=normalized_lang,
                    product_title_hint=title_hint,
                    skip_item_fetch=skip_item_fetch,
                )
            except TypeError:
                try:
                    return await self._enricher.enrich(
                        product_id,
                        base_price_usd=base_price,
                        force_refresh=force_refresh,
                        lang=normalized_lang,
                        product_title_hint=title_hint,
                    )
                except TypeError:
                    try:
                        return await self._enricher.enrich(
                            product_id,
                            base_price_usd=base_price,
                            lang=normalized_lang,
                        )
                    except TypeError:
                        return await self._enricher.enrich(product_id)

        sku_denied = _is_method_denied(
            self._api_client, "aliexpress.affiliate.product.sku.detail.get"
        )
        tier1_configured = getattr(self._enricher, "is_tier1_configured", False) is True

        async def _maybe_sku_detail() -> SkuDetailResponse | None:
            if sku_denied:
                return None
            return await self._api_client.get_product_sku_detail(
                product_id,
                ship_to_country=country,
                target_currency=currency,
                target_language=api_lang,
            )

        async def _maybe_tier1_enrich() -> EnrichmentResult | None:
            if not tier1_configured:
                return None
            return await _call_enrich()

        # 3. Phase 1: Execute Affiliate API calls (+ Tier-1 enrichment if configured) concurrently.
        (
            detail_res,
            links_res,
            sku_res,
            tier1_enrichment_res,
        ) = await asyncio.gather(
            self._api_client.get_product_detail(
                [product_id],
                tracking_id=tracking_id,
                country=country,
                target_currency=currency,
                target_language=api_lang,
            ),
            self._api_client.generate_affiliate_links(
                source_urls,
                tracking_id=tracking_id,
                ship_to_country=country,
            ),
            _maybe_sku_detail(),
            _maybe_tier1_enrich(),
            return_exceptions=True,
        )

        products: list[ProductDetail] = []
        detail_failed = False
        if isinstance(detail_res, BaseException):
            detail_failed = True
            logger.warning("productdetail.get failed for %s: %s", product_id, detail_res)
        elif isinstance(detail_res, list):
            products = detail_res

        generated_links: dict[str, GeneratedLink] = {}
        if isinstance(links_res, BaseException):
            logger.warning("link.generate failed for %s: %s", product_id, links_res)
        elif isinstance(links_res, dict):
            generated_links = links_res

        sku_detail: SkuDetailResponse | None = None
        if isinstance(sku_res, BaseException):
            logger.debug("product.sku.detail.get failed for %s: %s", product_id, sku_res)
        elif isinstance(sku_res, SkuDetailResponse):
            sku_detail = sku_res

        enrichment: EnrichmentResult = EnrichmentResult.empty()
        enrichment_executed = False
        if tier1_configured:
            enrichment_executed = True
            if isinstance(tier1_enrichment_res, BaseException):
                logger.debug("Tier-1 enrichment failed for %s: %s", product_id, tier1_enrichment_res)
            elif isinstance(tier1_enrichment_res, EnrichmentResult):
                enrichment = tier1_enrichment_res

        # 3b. If country-filtered productdetail.get returned empty (no error), retry once globally.
        if not products and not detail_failed and country:
            try:
                global_products = await self._api_client.get_product_detail(
                    [product_id],
                    tracking_id=tracking_id,
                    country=None,
                    target_currency=currency,
                    target_language="EN",
                )
                if isinstance(global_products, list) and global_products:
                    products = global_products
            except Exception as exc:
                logger.debug("Global productdetail.get retry failed for %s: %s", product_id, exc)

        # 3c. Resolve title hint:
        #     - On localized affiliate items, fetch official English title via productdetail.get
        #       so wholesale search gets clean English slugs while keeping localized title for display.
        #     - On non-affiliate items, fetch public og:title BEFORE Tier-2 enrichment (and skip
        #       re-fetching `/item/` inside enrich() so an `/item/` challenge never poisons wholesale).
        product: ProductDetail | None = products[0] if products else None
        en_api_title: str | None = None
        if (
            self._settings.enable_web_enrichment
            and not tier1_configured
            and product is not None
            and not detail_failed
            and api_lang != "EN"
            and _needs_english_title_hint(product.product_title, api_lang)
        ):
            try:
                en_products = await self._api_client.get_product_detail(
                    [product_id],
                    tracking_id=tracking_id,
                    country=country,
                    target_currency=currency,
                    target_language="EN",
                )
                if isinstance(en_products, list) and en_products and en_products[0].product_title:
                    en_api_title = en_products[0].product_title.strip()
            except Exception as exc:
                logger.debug("English title hint lookup failed for %s: %s", product_id, exc)

        preview: ProductDetail | None = None
        en_preview_title: str | None = None
        preview_attempted = False
        fetch_preview = getattr(self._enricher, "fetch_public_product_preview", None)

        if product is None and sku_detail is None and not enrichment.title and callable(fetch_preview):
            preview_attempted = True
            try:
                candidate = await fetch_preview(product_id, lang=normalized_lang)
                if isinstance(candidate, ProductDetail):
                    preview = candidate
            except Exception as exc:
                logger.debug(
                    "Public product preview fallback failed for %s: %s", product_id, exc
                )

            # If localized og:title lacked ASCII model/product tokens (and no message_text title),
            # also try English preview so wholesale search gets a clean URL-safe slug.
            if (
                normalized_lang != "en"
                and (preview is None or not build_wholesale_slugs(preview.product_title))
                and not build_wholesale_slugs(msg_title_hint)
            ):
                try:
                    en_cand = await fetch_preview(product_id, lang="en")
                    if isinstance(en_cand, ProductDetail) and en_cand.product_title:
                        en_preview_title = en_cand.product_title
                        if preview is None:
                            preview = en_cand
                except Exception as exc:
                    logger.debug("English public preview skipped for %s: %s", product_id, exc)

        # Pick the best title hint for wholesale search enrichment (works for both affiliate & non-affiliate).
        title_hint: str | None = None
        for candidate_title in (
            en_api_title,
            en_preview_title,
            sku_detail.en_title if sku_detail else None,
            product.product_title if product else None,
            sku_detail.title if sku_detail else None,
            preview.product_title if preview else None,
            msg_title_hint,
        ):
            if candidate_title and candidate_title.strip():
                if build_wholesale_slugs(candidate_title):
                    title_hint = candidate_title.strip()
                    break
                if title_hint is None:
                    title_hint = candidate_title.strip()

        initial_base_price = (
            product.effective_price_usd
            if product is not None and product.effective_price_usd is not None
            else hint_sale_price_usd
        )

        # 3d. Run enrichment (Tier 2 or injected mock enricher) with base price & clean title hint.
        if not enrichment_executed:
            try:
                enr_res = await _call_enrich(
                    base_price=initial_base_price,
                    title_hint=title_hint,
                    skip_item_fetch=preview_attempted,
                )
                if isinstance(enr_res, EnrichmentResult):
                    enrichment = enr_res
            except Exception as exc:
                logger.debug("Enrichment failed for %s: %s", product_id, exc)
                enrichment = EnrichmentResult.empty()

        # 4. Assemble monetized links early so fallback checks know if affiliate links exist.
        promo_direct = _extract_promo_link(generated_links, raw_direct) or (
            product.promotion_link.strip() if (product and product.promotion_link) else None
        )
        promo_coins_direct = _extract_promo_link(generated_links, raw_coins_direct)
        promo_coins_hub = _extract_promo_link(generated_links, raw_coins_hub)
        promo_bundle_deals = _extract_promo_link(generated_links, raw_bundle_deals)
        promo_super_deals = _extract_promo_link(generated_links, raw_super_deals)

        is_monetized = any(
            bool(link)
            for link in (
                promo_direct,
                promo_coins_direct,
                promo_coins_hub,
                promo_bundle_deals,
                promo_super_deals,
            )
        )

        # Resolve primary ProductDetail with progressive fallbacks so non-affiliate/Choice items work:
        #   1) productdetail.get (DZ, then global)
        #   2) product.sku.detail.get
        #   3) Tier-1 / Tier-2 enriched product payload (RapidAPI or zero-key wholesale + preview)
        #   4) Public AliExpress OpenGraph/JSON-LD item page preview (+ exact-ID product.query match)
        #   5) Minimal fallback if link.generate returned at least one monetized link
        used_public_fallback = False
        if product is None:
            if sku_detail is not None:
                product = _fallback_product_from_sku(product_id, sku_detail)
            elif any(
                val is not None
                for val in (
                    enrichment.title,
                    enrichment.sale_price_usd,
                    enrichment.store_name,
                    enrichment.image_url,
                )
            ):
                resolved_title = (
                    (preview.product_title if preview and preview.product_title else None)
                    or enrichment.title
                    or f"AliExpress Product #{product_id}"
                )
                resolved_image = (
                    (preview.product_main_image_url if preview else None)
                    or enrichment.image_url
                )
                resolved_sale = enrichment.sale_price_usd or (
                    preview.effective_price_usd if preview else None
                )
                product = ProductDetail(
                    product_id=product_id,
                    product_title=resolved_title,
                    product_main_image_url=resolved_image,
                    product_detail_url=raw_direct,
                    sale_price=resolved_sale,
                    target_sale_price=resolved_sale,
                    target_sale_price_currency="USD",
                    original_price=enrichment.original_price_usd,
                    target_original_price=enrichment.original_price_usd,
                    lastest_volume=enrichment.sales_count,
                    shop_name=enrichment.store_name,
                )
            else:
                # If we got a real title from public HTML, check if product.query indexes this EXACT product_id.
                if preview is not None and preview.product_title:
                    query_fn = getattr(self._api_client, "query_products", None)
                    if callable(query_fn):
                        short_kw = " ".join(preview.product_title.split()[:6])
                        try:
                            candidates = await query_fn(
                                keywords=short_kw,
                                tracking_id=tracking_id,
                                ship_to_country=country,
                                target_currency=currency,
                                target_language=api_lang,
                                page_size=10,
                            )
                            if isinstance(candidates, list):
                                exact = next(
                                    (
                                        c
                                        for c in candidates
                                        if isinstance(c, ProductDetail)
                                        and str(c.product_id).strip() == str(product_id).strip()
                                    ),
                                    None,
                                )
                                if exact is not None:
                                    product = exact
                        except Exception as exc:
                            logger.debug(
                                "Exact-ID product.query fallback skipped for %s: %s",
                                product_id,
                                exc,
                            )

                if product is None and preview is not None:
                    product = preview
                    used_public_fallback = True
                elif product is None and is_monetized:
                    product = ProductDetail(
                        product_id=product_id,
                        product_title=msg_title_hint or f"AliExpress Product #{product_id}",
                        product_detail_url=raw_direct,
                    )
                    used_public_fallback = True
                elif product is None:
                    return None

        # 4b. Fill missing USD prices, image, store name, and sales from enrichment or pdp_npi hints.
        product_updates: dict[str, Any] = {}
        detail_npi_sale, detail_npi_orig = extract_pdp_npi_prices(
            product.product_detail_url or ""
        )
        if product.effective_price_usd is None:
            recovered_sale = (
                enrichment.sale_price_usd
                or hint_sale_price_usd
                or detail_npi_sale
            )
            recovered_orig = (
                enrichment.original_price_usd
                or hint_original_price_usd
                or detail_npi_orig
            )
            if recovered_sale is not None:
                product_updates["sale_price"] = recovered_sale
                product_updates["target_sale_price"] = recovered_sale
                if recovered_orig is not None and recovered_orig >= recovered_sale:
                    product_updates["original_price"] = recovered_orig
                    product_updates["target_original_price"] = recovered_orig
        elif product.original_price_usd is None:
            recovered_orig = (
                enrichment.original_price_usd
                or hint_original_price_usd
                or detail_npi_orig
            )
            if recovered_orig is not None and recovered_orig > product.effective_price_usd:
                product_updates["original_price"] = recovered_orig
                product_updates["target_original_price"] = recovered_orig

        if not product.product_main_image_url and enrichment.image_url:
            product_updates["product_main_image_url"] = enrichment.image_url
        if not product.shop_name and enrichment.store_name:
            product_updates["shop_name"] = enrichment.store_name
        if product.lastest_volume is None and enrichment.sales_count is not None:
            product_updates["lastest_volume"] = enrichment.sales_count
        if product_updates:
            product = product.model_copy(update=product_updates)

        # 4c. Populate or fill 5-star product score, review count, and sales from enrichment.
        if sku_detail is None and any(
            val is not None
            for val in (
                enrichment.product_score,
                enrichment.review_count,
                enrichment.sales_count,
            )
        ):
            sku_detail = SkuDetailResponse(
                product_id=product_id,
                title=enrichment.title or product.product_title,
                image_link=enrichment.image_url or product.product_main_image_url,
                store_name=enrichment.store_name or product.shop_name,
                product_score=enrichment.product_score,
                review_number=enrichment.review_count,
                order_number=enrichment.sales_count,
            )
        elif sku_detail is not None:
            sku_updates: dict[str, Any] = {}
            if sku_detail.product_score is None and enrichment.product_score is not None:
                sku_updates["product_score"] = enrichment.product_score
            if sku_detail.review_number is None and enrichment.review_count is not None:
                sku_updates["review_number"] = enrichment.review_count
            if sku_detail.order_number is None and enrichment.sales_count is not None:
                sku_updates["order_number"] = enrichment.sales_count
            if not sku_detail.store_name and enrichment.store_name:
                sku_updates["store_name"] = enrichment.store_name
            if sku_updates:
                sku_detail = sku_detail.model_copy(update=sku_updates)

        # 5. Fetch dedicated shipping endpoint if SKU detail lacked shipping fees; fall back to enrichment shipping.
        shipping: ShippingInfo | None = None
        shipping_denied = _is_method_denied(
            self._api_client, "aliexpress.affiliate.product.shipping.get"
        )
        if (
            not shipping_denied
            and not _sku_has_shipping_fee(sku_detail)
            and product.sku_id
            and product.effective_price_usd is not None
        ):
            try:
                shipping = await self._api_client.get_product_shipping(
                    product_id=product_id,
                    sku_id=product.sku_id,
                    target_sale_price=f"{product.effective_price_usd:.2f}",
                    ship_to_country=country,
                    target_currency=currency,
                    target_language=api_lang,
                    tax_rate=product.tax_rate,
                )
            except Exception as exc:
                logger.debug("product.shipping.get unavailable for %s: %s", product_id, exc)
                shipping = None

        if shipping is None and (
            enrichment.shipping_fee_usd is not None or enrichment.delivery_days_text is not None
        ):
            shipping = ShippingInfo(
                shipping_fee=enrichment.shipping_fee_usd,
                ship_from_country=enrichment.ship_from_country,
                delivery_days=enrichment.delivery_days_text,
            )

        # 6. Derive coins USD price & normalize Welcome Deal price against authoritative base USD price.
        enrichment_updates: dict[str, Any] = {}
        if (
            enrichment.coins_discount_percent is not None
            and product.effective_price_usd is not None
        ):
            computed_coins_price = compute_coins_price(
                product.effective_price_usd,
                enrichment.coins_discount_percent,
            )
            if computed_coins_price is not None and (
                enrichment.coins_price_usd is None
                or (
                    enrichment.source == "direct_public"
                    and enrichment.sale_price_usd is not None
                    and abs(product.effective_price_usd - enrichment.sale_price_usd) > 0.001
                )
            ):
                enrichment_updates["coins_price_usd"] = computed_coins_price
        if (
            enrichment.welcome_deal_price_usd is not None
            and product.effective_price_usd is not None
            and enrichment.welcome_deal_price_usd >= product.effective_price_usd - 0.01
        ):
            enrichment_updates["welcome_deal_price_usd"] = None
        if enrichment_updates:
            enrichment = enrichment.model_copy(update=enrichment_updates)

        # 7. Assemble all 5 deep links using monetized s.click links wherever available and
        # per-link raw deep-link fallback otherwise (so partial monetization never hides buttons).
        links = AffiliateLinks(
            direct=promo_direct or raw_direct,
            coins_direct=promo_coins_direct or raw_coins_direct,
            coins_hub=promo_coins_hub or raw_coins_hub,
            bundle_deals=promo_bundle_deals or raw_bundle_deals,
            super_deals=promo_super_deals or raw_super_deals,
            is_monetized=is_monetized,
        )

        similar_products: list[ProductDetail] = []
        if not is_monetized:
            try:
                matched = await self._api_client.smart_match_products(
                    product_id=product_id,
                    tracking_id=tracking_id,
                    country=country,
                    target_currency=currency,
                    target_language=api_lang,
                )
                similar_products = matched[:3]
            except Exception as exc:
                logger.debug("smart_match_products failed for %s: %s", product_id, exc)

        # 8. Compute Algeria-focused shipping, customs, and restricted-item insights (no coupons).
        algeria = analyze_algeria_insights(
            product=product,
            sku_detail=sku_detail,
            shipping=shipping,
            promotions=[],
            admin_coupons=[],
            settings=self._settings,
        )

        bundle = EnrichedProductBundle(
            product_id=product_id,
            product=product,
            links=links,
            sku_detail=sku_detail,
            shipping=shipping,
            promotions=[],
            enrichment=enrichment,
            algeria=algeria,
            similar_products=similar_products,
            from_cache=False,
        )

        # 9. Persist bundle in SQLite cache (skip caching degraded transient-API fallbacks).
        if not (detail_failed and used_public_fallback):
            try:
                await self._db.set_cached_product(
                    cache_key,
                    bundle.model_dump_json(),
                    ttl_minutes=PRODUCT_CACHE_TTL_MINUTES,
                )
            except Exception as exc:
                logger.debug("Failed caching deal bundle for %s: %s", cache_key, exc)

        return bundle

    async def get_hot_deals(
        self,
        keywords: str | None = None,
        lang: str = "ar",
        limit: int = 5,
    ) -> list[ProductDetail]:
        """Query top hot AliExpress products for Algeria in USD."""
        if limit <= 0:
            return []

        tracking_id = await self.get_tracking_id()
        api_lang = map_api_language(lang)
        page_size = max(1, min(limit, 50))

        products = await self._api_client.query_hot_products(
            keywords=keywords,
            tracking_id=tracking_id,
            ship_to_country=self._settings.default_country,
            target_currency=self._settings.default_currency,
            target_language=api_lang,
            page_size=page_size,
        )
        return products[:limit]
