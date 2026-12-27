from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from ae_bot.aliexpress.models import (
    GeneratedLink,
    ProductDetail,
    PromotionItem,
    ShippingInfo,
    SkuDetailResponse,
    SkuInfo,
)
from ae_bot.aliexpress.signing import build_signed_payload
from ae_bot.config import Settings

logger = logging.getLogger(__name__)

_LINK_BATCH_SIZE = 50
_DEFAULT_PERMISSION_CACHE_TTL_SECONDS = 1800.0
_RATE_LIMIT_BAN_RE = re.compile(r"ban\s+will\s+last\s+(\d+(?:\.\d+)?)\s*second", re.IGNORECASE)


def _is_insufficient_permission(exc: AliExpressAPIError) -> bool:
    return (exc.code or "").lower() == "insufficientpermission" or (
        exc.sub_code or ""
    ).lower() == "insufficientpermission"


def _is_rate_limit_error(exc: AliExpressAPIError) -> bool:
    code = (exc.code or "").lower()
    sub_code = (exc.sub_code or "").lower()
    msg = (exc.message or "").lower()
    return (
        code in ("apicalllimit", "isp.apicalllimit", "ratelimit", "429")
        or sub_code in ("apicalllimit", "ratelimit")
        or "frequency exceeds the limit" in msg
        or "call limit" in msg
    )


def _parse_rate_limit_delay(exc: AliExpressAPIError, attempt: int) -> float:
    match = _RATE_LIMIT_BAN_RE.search(f"{exc.message} {exc.sub_msg or ''}")
    if match:
        try:
            seconds = float(match.group(1))
            return max(1.0, min(seconds + 0.3, 5.0))
        except ValueError:
            pass
    return min(1.2 * (attempt + 1), 5.0)


class AliExpressAPIError(Exception):
    """Error raised when the AliExpress TOP/IOP gateway or API returns an error."""

    def __init__(
        self,
        message: str = "",
        code: str | None = None,
        sub_code: str | None = None,
        sub_msg: str | None = None,
        request_id: str | None = None,
    ) -> None:
        self.code = str(code) if code is not None else None
        self.message = message
        self.sub_code = str(sub_code) if sub_code is not None else None
        self.sub_msg = sub_msg
        self.request_id = str(request_id) if request_id is not None else None

        parts = ["AliExpress API error"]
        if self.code:
            parts.append(f"code={self.code}")
        if self.message:
            parts.append(f"msg={self.message}")
        if self.sub_code:
            parts.append(f"sub_code={self.sub_code}")
        if self.sub_msg:
            parts.append(f"sub_msg={self.sub_msg}")
        if self.request_id:
            parts.append(f"request_id={self.request_id}")
        super().__init__(" | ".join(parts))


def _unwrap_list(container: Any, preferred_keys: tuple[str, ...] = ()) -> list[Any]:
    """Unwrap plain JSON lists or non-simplified TOP dict-wrapped lists like {'product': [...]}."""
    if isinstance(container, list):
        return container
    if isinstance(container, dict):
        for key in preferred_keys:
            val = container.get(key)
            if isinstance(val, list):
                return val
        if len(container) == 1:
            only_val = next(iter(container.values()))
            if isinstance(only_val, list):
                return only_val
    return []


def _link_collision_key(url: str) -> tuple[str, str]:
    """Key identifying AliExpress URLs that collide when batched in one link.generate call."""
    parts = urlsplit(url)
    if parts.netloc:
        return (parts.netloc.lower(), parts.path.rstrip("/"))
    return ("", url)


def _partition_conflict_free_batches(
    source_values: list[str],
    batch_size: int = _LINK_BATCH_SIZE,
) -> list[list[str]]:
    """Group URLs so no two entries in the same batch share the same (netloc, path)."""
    batches: list[list[str]] = []
    batch_keys: list[set[tuple[str, str]]] = []
    for sv in source_values:
        key = _link_collision_key(sv)
        placed = False
        for items, keys in zip(batches, batch_keys, strict=True):
            if len(items) < batch_size and key not in keys:
                items.append(sv)
                keys.add(key)
                placed = True
                break
        if not placed:
            batches.append([sv])
            batch_keys.append({key})
    return batches


class AliExpressClient:
    """Async client for AliExpress Affiliate TOP/IOP API (/sync, HMAC-SHA256, simplify=true)."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        *,
        max_retries: int = 2,
        retry_backoff: float = 0.25,
        min_request_interval: float | None = None,
        max_rate_limit_retries: int = 3,
        permission_cache_ttl: float = _DEFAULT_PERMISSION_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            verify=True,
            timeout=httpx.Timeout(15.0),
            headers={"Accept": "application/json"},
        )
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._min_request_interval = (
            max(0.0, float(settings.aliexpress_min_request_interval))
            if min_request_interval is None
            else max(0.0, float(min_request_interval))
        )
        self._max_rate_limit_retries = max(0, int(max_rate_limit_retries))
        self._permission_cache_ttl = max(0.0, float(permission_cache_ttl))
        self._clock = clock
        self._request_lock = asyncio.Lock()
        self._last_request_at: float | None = None
        self._permission_denied_until: dict[str, float] = {}

    def is_method_permission_denied(self, method: str) -> bool:
        """Return True when *method* recently failed with InsufficientPermission."""
        until = self._permission_denied_until.get(method)
        return until is not None and self._clock() < until

    async def _pace_request(self) -> None:
        """Space outgoing gateway calls to avoid per-second ApiCallLimit bursts."""
        if self._min_request_interval <= 0:
            return
        async with self._request_lock:
            now = self._clock()
            if self._last_request_at is not None:
                wait = self._min_request_interval - (now - self._last_request_at)
                if wait > 0:
                    await asyncio.sleep(wait)
            self._last_request_at = self._clock()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> AliExpressClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _raise_if_gateway_error(self, data: dict[str, Any]) -> None:
        # 1. AE TOP wrapped error: {"error_response": {"code": ..., "msg": ..., "sub_code": ..., ...}}
        err = data.get("error_response")
        if isinstance(err, dict):
            raise AliExpressAPIError(
                message=str(err.get("msg") or err.get("message") or "Unknown TOP error"),
                code=err.get("code"),
                sub_code=err.get("sub_code"),
                sub_msg=err.get("sub_msg"),
                request_id=err.get("request_id"),
            )

        # 2. Flat IOP gateway error: {"type": "ISV"|"ISP"|"SYSTEM", "code": "...", "message": "..."}
        err_type = data.get("type")
        code = data.get("code")
        code_str = "" if code is None else str(code)
        if err_type in ("ISV", "ISP", "SYSTEM") and code_str not in ("", "0"):
            raise AliExpressAPIError(
                message=str(data.get("message") or data.get("msg") or "Unknown IOP error"),
                code=code_str,
                sub_code=data.get("sub_code"),
                sub_msg=data.get("sub_msg"),
                request_id=data.get("request_id"),
            )

        # 3. Fallback flat error when neither business envelope nor success=True is present
        if (
            code is not None
            and code_str not in ("", "0", "200")
            and data.get("success") is not True
            and "resp_result" not in data
            and "result" not in data
        ):
            raise AliExpressAPIError(
                message=str(data.get("message") or data.get("msg") or "Unknown API error"),
                code=code_str,
                sub_code=data.get("sub_code"),
                sub_msg=data.get("sub_msg"),
                request_id=data.get("request_id"),
            )

    def _extract_resp_result(self, data: dict[str, Any]) -> dict[str, Any]:
        """Extract Envelope #1: resp_result.{resp_code, resp_msg, result}."""
        resp_result = data.get("resp_result")
        if not isinstance(resp_result, dict):
            return {}
        resp_code = resp_result.get("resp_code")
        if resp_code is not None and str(resp_code) not in ("200", "0"):
            raise AliExpressAPIError(
                message=str(resp_result.get("resp_msg") or "Affiliate business error"),
                code=str(resp_code),
                request_id=data.get("request_id"),
            )
        inner = resp_result.get("result")
        return inner if isinstance(inner, dict) else {}

    async def call(self, method: str, biz_params: dict[str, Any]) -> dict[str, Any]:
        if self.is_method_permission_denied(method):
            raise AliExpressAPIError(
                message=f"Skipping {method}: cached InsufficientPermission",
                code="InsufficientPermission",
            )

        for rate_attempt in range(self._max_rate_limit_retries + 1):
            payload = build_signed_payload(
                app_key=self._settings.aliexpress_app_key,
                app_secret=self._settings.aliexpress_app_secret.get_secret_value(),
                method=method,
                biz_params=biz_params,
            )

            last_exc: Exception | None = None
            response: httpx.Response | None = None
            for attempt in range(self._max_retries + 1):
                await self._pace_request()
                try:
                    response = await self._client.post(
                        self._settings.aliexpress_api_url,
                        data=payload,
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                            "Accept": "application/json",
                        },
                    )
                    if response.status_code >= 500 and attempt < self._max_retries:
                        await asyncio.sleep(self._retry_backoff * (2**attempt))
                        continue
                    break
                except httpx.TransportError as exc:
                    last_exc = exc
                    if attempt < self._max_retries:
                        await asyncio.sleep(self._retry_backoff * (2**attempt))
                        continue
                    raise AliExpressAPIError(
                        message=f"Network error calling {method}: {exc}",
                        code="TRANSPORT_ERROR",
                    ) from exc

            if response is None:
                raise AliExpressAPIError(
                    message=f"No response received for {method}: {last_exc}",
                    code="TRANSPORT_ERROR",
                )

            try:
                raw_json = response.json()
            except ValueError as exc:
                raise AliExpressAPIError(
                    message=f"Invalid JSON response (HTTP {response.status_code}) for {method}",
                    code=f"HTTP_{response.status_code}",
                ) from exc

            if not isinstance(raw_json, dict):
                raise AliExpressAPIError(
                    message=f"Unexpected non-object JSON response for {method}",
                    code="INVALID_RESPONSE",
                )

            try:
                # Check gateway errors before and after unwrapping <method_underscored>_response
                self._raise_if_gateway_error(raw_json)

                wrapper_key = f"{method.replace('.', '_')}_response"
                if wrapper_key in raw_json and isinstance(raw_json[wrapper_key], dict):
                    data = raw_json[wrapper_key]
                    self._raise_if_gateway_error(data)
                else:
                    data = raw_json
            except AliExpressAPIError as exc:
                if _is_insufficient_permission(exc) and self._permission_cache_ttl > 0:
                    self._permission_denied_until[method] = (
                        self._clock() + self._permission_cache_ttl
                    )
                    logger.info(
                        "Caching InsufficientPermission for %s (%.0fs TTL) to save API QPS",
                        method,
                        self._permission_cache_ttl,
                    )
                    raise
                if _is_rate_limit_error(exc) and rate_attempt < self._max_rate_limit_retries:
                    delay = _parse_rate_limit_delay(exc, rate_attempt)
                    logger.info(
                        "AliExpress ApiCallLimit on %s (attempt %d/%d); sleeping %.1fs before retry",
                        method,
                        rate_attempt + 1,
                        self._max_rate_limit_retries,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

            if response.status_code >= 400:
                raise AliExpressAPIError(
                    message=f"HTTP {response.status_code} error for {method}",
                    code=f"HTTP_{response.status_code}",
                    request_id=data.get("request_id"),
                )

            return data

        raise AliExpressAPIError(
            message=f"Exhausted retries calling {method}",
            code="ApiCallLimit",
        )

    async def get_product_detail(
        self,
        product_ids: list[str],
        tracking_id: str | None = None,
        country: str | None = "DZ",
        target_currency: str = "USD",
        target_language: str = "AR",
    ) -> list[ProductDetail]:
        cleaned_ids = [str(pid).strip() for pid in product_ids if str(pid).strip()]
        if not cleaned_ids:
            return []

        params: dict[str, Any] = {
            "product_ids": ",".join(cleaned_ids),
            "target_currency": target_currency,
            "target_language": target_language,
        }
        if country and country.strip():
            params["country"] = country.strip()
        effective_tracking = tracking_id or self._settings.aliexpress_tracking_id
        if effective_tracking:
            params["tracking_id"] = effective_tracking

        data = await self.call("aliexpress.affiliate.productdetail.get", params)
        result = self._extract_resp_result(data)
        raw_products = _unwrap_list(result.get("products"), ("product",))
        return [ProductDetail.model_validate(item) for item in raw_products if isinstance(item, dict)]

    async def _generate_links_single_batch(
        self,
        chunk: list[str],
        tracking_id: str,
        promotion_link_type: int,
        ship_to_country: str,
    ) -> dict[str, GeneratedLink]:
        params: dict[str, Any] = {
            "source_values": ",".join(chunk),
            "promotion_link_type": promotion_link_type,
            "tracking_id": tracking_id,
            "ship_to_country": ship_to_country,
        }
        data = await self.call("aliexpress.affiliate.link.generate", params)
        result = self._extract_resp_result(data)
        raw_links = _unwrap_list(result.get("promotion_links"), ("promotion_link",))
        parsed: dict[str, GeneratedLink] = {}
        for item in raw_links:
            if not isinstance(item, dict):
                continue
            link = GeneratedLink.model_validate(item)
            parsed[link.source_value] = link
        return parsed

    async def _generate_links_batch(
        self,
        source_values: list[str],
        tracking_id: str,
        promotion_link_type: int,
        ship_to_country: str,
    ) -> dict[str, GeneratedLink]:
        batches = _partition_conflict_free_batches(source_values, _LINK_BATCH_SIZE)
        outcomes: list[dict[str, GeneratedLink] | Exception] = []
        empty_collision_keys: set[tuple[str, str]] = set()

        for chunk in batches:
            # Skip redundant type=2 retries for the same (netloc, path) once AliExpress returned 405 empty.
            if (
                promotion_link_type == 2
                and len(chunk) == 1
                and _link_collision_key(chunk[0]) in empty_collision_keys
            ):
                outcomes.append({})
                continue
            try:
                res = await self._generate_links_single_batch(
                    chunk=chunk,
                    tracking_id=tracking_id,
                    promotion_link_type=promotion_link_type,
                    ship_to_country=ship_to_country,
                )
                outcomes.append(res)
            except Exception as exc:
                outcomes.append(exc)
                if (
                    promotion_link_type == 2
                    and isinstance(exc, AliExpressAPIError)
                    and str(exc.code or "") == "405"
                ):
                    for sv in chunk:
                        empty_collision_keys.add(_link_collision_key(sv))

        results: dict[str, GeneratedLink] = {}
        first_error: Exception | None = None
        multi_batch_inputs: list[str] = []

        for chunk, outcome in zip(batches, outcomes, strict=True):
            if isinstance(outcome, Exception):
                if first_error is None:
                    first_error = outcome
                continue
            results.update(outcome)
            if len(chunk) > 1:
                multi_batch_inputs.extend(chunk)

        if not results and first_error is not None:
            raise first_error

        # Retry individually with the SAME promotion_link_type if AliExpress silently omitted
        # any URL from a multi-URL batch.
        omitted = [sv for sv in multi_batch_inputs if sv not in results]
        for sv in omitted:
            try:
                single_res = await self._generate_links_single_batch(
                    chunk=[sv],
                    tracking_id=tracking_id,
                    promotion_link_type=promotion_link_type,
                    ship_to_country=ship_to_country,
                )
                results.update(single_res)
            except Exception:
                continue

        return results

    async def generate_affiliate_links(
        self,
        source_values: list[str],
        tracking_id: str | None = None,
        promotion_link_type: int = 0,
        ship_to_country: str = "DZ",
    ) -> dict[str, GeneratedLink]:
        unique_values: list[str] = []
        seen: set[str] = set()
        for value in source_values:
            cleaned = value.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                unique_values.append(cleaned)
        if not unique_values:
            return {}

        effective_tracking = tracking_id or self._settings.aliexpress_tracking_id
        results = await self._generate_links_batch(
            source_values=unique_values,
            tracking_id=effective_tracking,
            promotion_link_type=promotion_link_type,
            ship_to_country=ship_to_country,
        )

        # If normal link generation (type=0) left missing/empty links, retry those once with
        # hot link (type=2) using conflict-free batches.
        if promotion_link_type == 0:
            missing = [
                sv for sv in unique_values if sv not in results or not results[sv].promotion_link
            ]
            if missing:
                try:
                    fallback = await self._generate_links_batch(
                        source_values=missing,
                        tracking_id=effective_tracking,
                        promotion_link_type=2,
                        ship_to_country=ship_to_country,
                    )
                    for sv, link in fallback.items():
                        if link.promotion_link or sv not in results:
                            results[sv] = link
                except AliExpressAPIError:
                    logger.debug(
                        "Fallback promotion_link_type=2 retry failed for %d links",
                        len(missing),
                    )

        return results

    async def get_product_sku_detail(
        self,
        product_id: str,
        ship_to_country: str = "DZ",
        target_currency: str = "USD",
        target_language: str = "AR",
        need_deliver_info: str = "Yes",
    ) -> SkuDetailResponse | None:
        params: dict[str, Any] = {
            "product_id": str(product_id).strip(),
            "ship_to_country": ship_to_country,
            "target_currency": target_currency,
            "target_language": target_language,
            "need_deliver_info": need_deliver_info,
        }
        data = await self.call("aliexpress.affiliate.product.sku.detail.get", params)

        # Envelope #2: result.{code, success, result.{ae_item_info, ae_item_sku_info}}
        outer = data.get("result")
        if not isinstance(outer, dict):
            return None
        if outer.get("success") is False:
            return None

        payload = outer.get("result") if isinstance(outer.get("result"), dict) else outer
        base_info = payload.get("ae_item_info")
        if not isinstance(base_info, dict) or not base_info:
            return None

        raw_skus = _unwrap_list(
            payload.get("ae_item_sku_info"),
            ("traffic_item_sku_info", "sku_info"),
        )
        skus = [SkuInfo.model_validate(item) for item in raw_skus if isinstance(item, dict)]

        return SkuDetailResponse.model_validate(
            {
                "product_id": base_info.get("product_id") or str(product_id),
                "title": base_info.get("title"),
                "en_title": base_info.get("en_title"),
                "image_link": base_info.get("image_link"),
                "store_name": base_info.get("store_name"),
                "product_score": base_info.get("product_score"),
                "review_number": base_info.get("review_number"),
                "order_number": base_info.get("order_number"),
                "skus": skus,
            }
        )

    async def get_product_shipping(
        self,
        product_id: str,
        sku_id: str,
        target_sale_price: str,
        ship_to_country: str = "DZ",
        target_currency: str = "USD",
        target_language: str = "AR",
        tax_rate: str | None = None,
    ) -> ShippingInfo | None:
        effective_tax_rate = (
            str(tax_rate).strip() if tax_rate is not None and str(tax_rate).strip() else "0.00"
        )
        params: dict[str, Any] = {
            "product_id": str(product_id).strip(),
            "sku_id": str(sku_id).strip(),
            "target_sale_price": str(target_sale_price).strip(),
            "ship_to_country": ship_to_country,
            "target_currency": target_currency,
            "target_language": target_language,
            "tax_rate": effective_tax_rate,
        }

        data = await self.call("aliexpress.affiliate.product.shipping.get", params)
        result = self._extract_resp_result(data)
        if not result:
            return None
        return ShippingInfo.model_validate(result)

    async def get_promotion_info(
        self,
        product_id: str,
        ship_to_country: str = "DZ",
        currency: str = "USD",
        target_language: str = "AR",
    ) -> list[PromotionItem]:
        params: dict[str, Any] = {
            "product_id": str(product_id).strip(),
            "ship_to_country": ship_to_country,
            "currency": currency,
            "target_language": target_language,
        }
        data = await self.call("aliexpress.affiliate.promotion.info.get", params)

        # Envelope #3: root {code, msg, success, result.{promotion_results: [{product_id, promotions: [...]}]}}
        if data.get("success") is False:
            return []
        result = data.get("result")
        if not isinstance(result, dict):
            return []

        promo_results = _unwrap_list(
            result.get("promotion_results"),
            ("promotion_item_result",),
        )
        items: list[PromotionItem] = []
        for entry in promo_results:
            if not isinstance(entry, dict):
                continue
            raw_promos = _unwrap_list(entry.get("promotions"), ("promotion_detail",))
            for promo in raw_promos:
                if isinstance(promo, dict):
                    items.append(PromotionItem.model_validate(promo))
        return items

    async def query_products(
        self,
        keywords: str | None = None,
        tracking_id: str | None = None,
        ship_to_country: str = "DZ",
        target_currency: str = "USD",
        target_language: str = "AR",
        page_size: int = 5,
        sort: str = "LAST_VOLUME_DESC",
    ) -> list[ProductDetail]:
        params: dict[str, Any] = {
            "ship_to_country": ship_to_country,
            "target_currency": target_currency,
            "target_language": target_language,
            "page_size": max(1, min(int(page_size), 50)),
            "sort": sort,
        }
        if keywords and keywords.strip():
            params["keywords"] = keywords.strip()
        effective_tracking = tracking_id or self._settings.aliexpress_tracking_id
        if effective_tracking:
            params["tracking_id"] = effective_tracking

        data = await self.call("aliexpress.affiliate.product.query", params)
        result = self._extract_resp_result(data)
        raw_products = _unwrap_list(result.get("products"), ("product",))
        return [ProductDetail.model_validate(item) for item in raw_products if isinstance(item, dict)]

    async def query_hot_products(
        self,
        keywords: str | None = None,
        tracking_id: str | None = None,
        ship_to_country: str = "DZ",
        target_currency: str = "USD",
        target_language: str = "AR",
        page_size: int = 5,
        sort: str = "LAST_VOLUME_DESC",
    ) -> list[ProductDetail]:
        params: dict[str, Any] = {
            "ship_to_country": ship_to_country,
            "target_currency": target_currency,
            "target_language": target_language,
            "page_size": max(1, min(int(page_size), 50)),
            "sort": sort,
        }
        if keywords and keywords.strip():
            params["keywords"] = keywords.strip()
        effective_tracking = tracking_id or self._settings.aliexpress_tracking_id
        if effective_tracking:
            params["tracking_id"] = effective_tracking

        try:
            data = await self.call("aliexpress.affiliate.hotproduct.query", params)
        except AliExpressAPIError as exc:
            if (exc.code or "").lower() == "insufficientpermission" or (
                exc.sub_code or ""
            ).lower() == "insufficientpermission":
                logger.info(
                    "aliexpress.affiliate.hotproduct.query returned InsufficientPermission; "
                    "falling back to aliexpress.affiliate.product.query"
                )
                return await self.query_products(
                    keywords=keywords,
                    tracking_id=tracking_id,
                    ship_to_country=ship_to_country,
                    target_currency=target_currency,
                    target_language=target_language,
                    page_size=page_size,
                    sort=sort,
                )
            raise

        result = self._extract_resp_result(data)
        raw_products = _unwrap_list(result.get("products"), ("product",))
        return [ProductDetail.model_validate(item) for item in raw_products if isinstance(item, dict)]

    async def smart_match_products(
        self,
        product_id: str,
        tracking_id: str | None = None,
        country: str = "DZ",
        target_currency: str = "USD",
        target_language: str = "AR",
        device_id: str = "ae_bot_dz_001",
    ) -> list[ProductDetail]:
        params: dict[str, Any] = {
            "product_id": str(product_id).strip(),
            "country": country,
            "target_currency": target_currency,
            "target_language": target_language,
            "device_id": device_id.strip() or "ae_bot_dz_001",
        }
        effective_tracking = tracking_id or self._settings.aliexpress_tracking_id
        if effective_tracking:
            params["tracking_id"] = effective_tracking

        data = await self.call("aliexpress.affiliate.product.smartmatch", params)
        result = self._extract_resp_result(data)
        raw_products = _unwrap_list(result.get("products"), ("product",))
        return [ProductDetail.model_validate(item) for item in raw_products if isinstance(item, dict)]
