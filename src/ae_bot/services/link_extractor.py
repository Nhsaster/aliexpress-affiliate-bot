"""AliExpress URL extraction, SSRF-safe redirect resolution, and product ID parsing."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from ae_bot.storage.database import Database

logger = logging.getLogger(__name__)

# Domains permitted for outbound HTTP resolution (SSRF protection).
ALLOWED_FETCH_DOMAINS: tuple[str, ...] = (
    "aliexpress.com",
    "aliexpress.us",
    "aliexpress.ru",
    "s.click.aliexpress.com",
    "a.aliexpress.com",
    "star.aliexpress.com",
    "alicdn.com",
    "alibaba.com",
)

# Domains recognized as AliExpress link candidates in incoming user messages.
CANDIDATE_DOMAINS: tuple[str, ...] = (
    "aliexpress.com",
    "aliexpress.us",
    "aliexpress.ru",
)

MAX_REDIRECT_HOPS = 6
MAX_DECODE_DEPTH = 4
DEFAULT_TIMEOUT_SECONDS = 8.0

_DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_TRAILING_PUNCTUATION = ".,;:!?)]}>\"'`،؟»”’"

# Matches full http(s) URLs with ASCII RFC-3986 characters so glued Arabic/emoji text stops cleanly.
_FULL_URL_RE = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)

# Matches schemeless AliExpress links such as `a.aliexpress.com/_mXYZ` or `www.aliexpress.com/item/123.html`.
_SCHEMELESS_AE_URL_RE = re.compile(
    r"(?<![A-Za-z0-9@/_.-])"
    r"(?:(?:[A-Za-z0-9-]+\.)*aliexpress\.(?:com|us|ru))"
    r"(?:/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*)?",
    re.IGNORECASE,
)

# Matches bare 11-16 digit AliExpress product IDs (avoiding phone numbers starting with '+').
_BARE_ID_RE = re.compile(r"(?<![\d+])(\d{11,16})(?!\d)")

# Direct product ID extraction patterns in URL paths.
_PATH_ID_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"/item/(?:[^/?#]+/)?(\d{9,20})(?:\.html)?(?:[/?#]|$)", re.IGNORECASE),
    re.compile(r"/i/(\d{9,20})(?:\.html)?(?:[/?#]|$)", re.IGNORECASE),
    re.compile(r"/store/product/[^/?#]+/\d+_(\d{9,20})(?:\.html)?", re.IGNORECASE),
    re.compile(r"/product/(\d{9,20})(?:\.html)?(?:[/?#]|$)", re.IGNORECASE),
)

_ID_QUERY_KEYS: tuple[str, ...] = (
    "productIds",
    "productids",
    "productId",
    "productid",
    "product_id",
    "itemId",
    "itemid",
    "item_id",
    "itemIds",
    "item_ids",
    "objectId",
    "objectid",
    "bizId",
    "detailId",
    "goodsId",
)

_NESTED_URL_QUERY_KEYS: tuple[str, ...] = (
    "redirectUrl",
    "redirecturl",
    "redirect_url",
    "dl_target_url",
    "target_url",
    "targetUrl",
    "returnUrl",
    "af_dp",
    "dp",
    "url",
    "u",
)

# HTML/JS patterns for extracting redirects or embedded IDs.
_META_REFRESH_URL_RE = re.compile(r"url\s*=\s*['\"]?([^'\"\s;>]+)", re.IGNORECASE)
_JS_REDIRECT_RE = re.compile(
    r"(?:window|top|self)?\.?location(?:\.href)?\s*(?:=|\.(?:replace|assign)\()\s*"
    r"['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
_HTML_ITEM_URL_RE = re.compile(
    r"https?:\\/\\/[^\"'\s<>]*aliexpress\.(?:com|us|ru)\\/(?:item|i)\\/(\d{9,20})\.html"
    r"|https?://[^\"'\s<>]*aliexpress\.(?:com|us|ru)/(?:item|i)/(\d{9,20})\.html",
    re.IGNORECASE,
)
_RUNPARAMS_ID_RE = re.compile(
    r"""["'](?:productId|itemId|product_id)["']\s*:\s*["']?(\d{9,20})["']?""",
    re.IGNORECASE,
)
_HTML_PRODUCT_IDS_PARAM_RE = re.compile(
    r"productIds(?:=|%3D)(\d{9,20})(?:(?::|%3A)\d+)?",
    re.IGNORECASE,
)
_CHALLENGE_MARKERS: tuple[str, ...] = (
    "___tmd___/punish",
    "rgv587_flag",
    "x5sec",
)


def _clean_url_token(raw: str) -> str:
    """Strip surrounding whitespace and trailing sentence punctuation from a URL."""
    url = raw.strip()
    while url and url[-1] in _TRAILING_PUNCTUATION:
        # Preserve balanced closing parentheses inside URLs (rare but safe).
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def _normalize_url(url: str) -> str:
    """Ensure a URL has an http/https scheme."""
    cleaned = _clean_url_token(url)
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        return f"https:{cleaned}"
    if not re.match(r"^https?://", cleaned, re.IGNORECASE):
        return f"https://{cleaned}"
    return cleaned


def _host_matches_allowlist(host: str, allowlist: tuple[str, ...]) -> bool:
    normalized = host.rstrip(".").lower()
    if not normalized:
        return False
    return any(normalized == domain or normalized.endswith(f".{domain}") for domain in allowlist)


def is_allowed_fetch_url(url: str) -> bool:
    """Return True iff *url* is an http(s) URL pointing to an allowlisted AliExpress/Alibaba host."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    host = parsed.hostname or ""
    return _host_matches_allowlist(host, ALLOWED_FETCH_DOMAINS)


def is_candidate_aliexpress_url(url: str) -> bool:
    """Return True iff *url* is a valid http(s) AliExpress URL candidate."""
    if not is_allowed_fetch_url(url):
        return False
    parsed = urlsplit(url)
    return _host_matches_allowlist(parsed.hostname or "", CANDIDATE_DOMAINS)


def _slice_utf16(text: str, offset: int, length: int) -> str:
    """Slice *text* using Telegram's UTF-16 code unit offsets."""
    if offset < 0 or length <= 0:
        return ""
    encoded = text.encode("utf-16-le")
    start_byte = offset * 2
    end_byte = (offset + length) * 2
    if start_byte >= len(encoded):
        return ""
    return encoded[start_byte:end_byte].decode("utf-16-le", errors="ignore")


def _extract_id_from_param_value(raw_value: str) -> str | None:
    """Extract numeric product ID from query param values like `100500123:120000456`."""
    decoded = unquote(raw_value).strip()
    for part in re.split(r"[,|;]", decoded):
        token = part.strip().split(":", 1)[0].strip()
        if re.fullmatch(r"\d{9,20}", token):
            return token
    return None


def extract_product_id_from_url(url: str, _depth: int = 0) -> str | None:
    """Extract a numeric AliExpress product ID directly from a URL without network I/O."""
    if not url or _depth > MAX_DECODE_DEPTH:
        return None

    candidate = url.strip()
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"

    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None

    # 1. Check URL path (and unquoted path) against standard AliExpress patterns.
    for path_variant in (parsed.path, unquote(parsed.path)):
        for pattern in _PATH_ID_PATTERNS:
            match = pattern.search(path_variant)
            if match:
                return match.group(1)

    # 2. Check query parameters (including fragment query params).
    query_sources = [parsed.query]
    if parsed.fragment:
        if "?" in parsed.fragment:
            query_sources.append(parsed.fragment.split("?", 1)[1])
        else:
            query_sources.append(parsed.fragment)
        # Also check fragment as a path/URL directly.
        for pattern in _PATH_ID_PATTERNS:
            match = pattern.search(unquote(parsed.fragment))
            if match:
                return match.group(1)

    for raw_query in query_sources:
        if not raw_query:
            continue
        params = parse_qs(raw_query, keep_blank_values=False)

        for key in _ID_QUERY_KEYS:
            for val in params.get(key, []):
                pid = _extract_id_from_param_value(val)
                if pid:
                    return pid

        for key in _NESTED_URL_QUERY_KEYS:
            for val in params.get(key, []):
                nested = unquote(val).strip()
                # Handle double-encoded redirect URLs cleanly.
                if "%3A%2F%2F" in nested or "%2F" in nested:
                    nested = unquote(nested).strip()
                if not nested:
                    continue
                if re.fullmatch(r"\d{9,20}", nested):
                    return nested
                pid = extract_product_id_from_url(nested, _depth=_depth + 1)
                if pid:
                    return pid

    return None


def _unescape_js_url(raw: str) -> str:
    """Unescape common JS URL escapes such as `\\/` and `\\u002F`."""
    return (
        raw.replace("\\/", "/")
        .replace("\\u002F", "/")
        .replace("\\u002f", "/")
        .replace("\\u0026", "&")
        .replace("&amp;", "&")
        .strip()
    )


def extract_from_html(html: str, base_url: str) -> tuple[str | None, str | None]:
    """Parse HTML for an embedded product ID or a next redirect URL.

    Returns ``(product_id, next_url)`` where at most one is needed by the caller.
    """
    if not html:
        return None, None

    candidate_urls: list[str] = []

    try:
        soup = BeautifulSoup(html, "html.parser")

        # 1. <meta http-equiv="refresh" content="0;url=...">
        for meta in soup.find_all("meta"):
            http_equiv = str(meta.get("http-equiv") or "").lower()
            if http_equiv == "refresh":
                content = str(meta.get("content") or "")
                match = _META_REFRESH_URL_RE.search(content)
                if match:
                    candidate_urls.append(urljoin(base_url, _unescape_js_url(match.group(1))))

            prop = str(meta.get("property") or meta.get("name") or "").lower()
            if prop == "og:url":
                content = str(meta.get("content") or "").strip()
                if content:
                    candidate_urls.append(urljoin(base_url, content))

        # 2. <link rel="canonical" href="...">
        for link in soup.find_all("link"):
            rels = link.get("rel") or []
            if isinstance(rels, str):
                rels = [rels]
            if any(str(r).lower() == "canonical" for r in rels):
                href = str(link.get("href") or "").strip()
                if href:
                    candidate_urls.append(urljoin(base_url, href))
    except Exception:
        logger.debug("BeautifulSoup HTML parsing failed; continuing with regex extraction")

    # 3. JavaScript redirects (window.location / location.replace).
    for match in _JS_REDIRECT_RE.finditer(html):
        raw_target = _unescape_js_url(match.group(1))
        if raw_target and not raw_target.startswith(("javascript:", "about:", "#")):
            candidate_urls.append(urljoin(base_url, raw_target))

    # Check if any extracted URL immediately yields a product ID (validating host first!).
    next_allowed_url: str | None = None
    for candidate in candidate_urls:
        normalized = _normalize_url(candidate)
        if not is_allowed_fetch_url(normalized):
            continue
        pid = extract_product_id_from_url(normalized)
        if pid:
            return pid, None
        if next_allowed_url is None and normalized != base_url:
            next_allowed_url = normalized

    # 4. Direct embedded item URLs / runParams product IDs in HTML body.
    url_match = _HTML_ITEM_URL_RE.search(html)
    if url_match:
        pid = url_match.group(1) or url_match.group(2)
        if pid:
            return pid, None

    param_match = _HTML_PRODUCT_IDS_PARAM_RE.search(html)
    if param_match:
        return param_match.group(1), None

    runparams_match = _RUNPARAMS_ID_RE.search(html)
    if runparams_match:
        return runparams_match.group(1), None

    return None, next_allowed_url


@dataclass(frozen=True, slots=True)
class ResolvedProduct:
    """Resolved AliExpress product ID plus any USD price hints carried in URL parameters."""

    product_id: str
    sale_price_usd: float | None = None
    original_price_usd: float | None = None


_PRICE_TOKEN_RE = re.compile(r"(\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)")
_SHARE_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"i\s+just\s+found\s+this\s+on\s+aliexpress\s*[:!؟]?"
    r"|je\s+viens\s+de\s+trouver\s+cet?\s+article(?:\s+incroyable)?\s+sur\s+aliexpress\s*[:!؟]?"
    r"|j['’]ai\s+trouv[ée]\s+cet?\s+article(?:\s+incroyable)?\s+sur\s+aliexpress\s*[:!؟]?"
    r"|لقد\s+وجدت\s+هذا\s+المنتج(?:\s+الرائع)?\s+على\s+aliexpress\s*[:!؟]?"
    r"|check\s+out(?:\s+this(?:\s+deal)?)?\s*[:!]?"
    r")",
    re.IGNORECASE,
)
_SHARE_PRICE_PREFIX_RE = re.compile(
    r"(?:US\s*\$|\$|€|EUR|USD|DZD|DA)\s*\d[\d,]*(?:\.\d+)?\s*(?:DA|DZD|USD|EUR)?\s*[|:\-–—]?",
    re.IGNORECASE,
)
_SHARE_WORD_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]+")


def extract_title_hint_from_message_text(message_text: str | None) -> str | None:
    """Extract a clean product-title hint from shared AliExpress message text, if present.

    Returns None for bare URLs, bare product IDs, or short generic captions (e.g. 'Deal photo!').
    """
    if not message_text or not message_text.strip():
        return None

    cleaned = _FULL_URL_RE.sub(" ", message_text)
    cleaned = _SCHEMELESS_AE_URL_RE.sub(" ", cleaned)
    cleaned = _BARE_ID_RE.sub(" ", cleaned)
    cleaned = _SHARE_BOILERPLATE_RE.sub(" ", cleaned)
    cleaned = _SHARE_PRICE_PREFIX_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[|•·]+", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" \t\r\n.,;:!?-–—/\\|\"'،؟»”’")
    if not cleaned:
        return None

    words = _SHARE_WORD_RE.findall(cleaned)
    has_model_token = any(
        re.search(r"[A-Za-z]", tok) and re.search(r"\d", tok) for tok in words
    )
    if len(words) < 3 and not (has_model_token and len(words) >= 2):
        return None
    if len(cleaned) < 8:
        return None
    return cleaned[:180]


def _safe_pos_float(token: str) -> float | None:
    """Parse positive numeric price tokens including currency prefixes like 'US $5.29' or '$10.54'."""
    cleaned = token.strip()
    if not cleaned:
        return None
    match = _PRICE_TOKEN_RE.search(cleaned)
    if not match:
        return None
    try:
        val = float(match.group(1).replace(",", ""))
        return round(val, 2) if val > 0 else None
    except (ValueError, TypeError):
        return None


def extract_pdp_npi_prices(url: str) -> tuple[float | None, float | None]:
    """Extract (sale_price_usd, original_price_usd) from AliExpress `pdp_npi` query param if USD."""
    if not url or "pdp_npi" not in url:
        return None, None
    normalized_url = url.replace("&amp;", "&")
    try:
        parsed = urlsplit(normalized_url)
        params = parse_qs(parsed.query, keep_blank_values=False)
    except ValueError:
        return None, None

    for raw_val in params.get("pdp_npi", []):
        decoded = unquote(unquote(raw_val))
        # Typical formats:
        #   6@dis!USD!230.00!135.70!!!230.00!135.70!@...
        #   6@dis!USD!US $10.54!US $5.29!!!69.87!35.05!@...
        parts = decoded.split("!")
        if len(parts) < 4:
            continue
        currency = parts[1].strip().upper()
        if currency != "USD":
            continue
        orig = _safe_pos_float(parts[2])
        sale = _safe_pos_float(parts[3])
        if sale is not None or orig is not None:
            if sale is None:
                sale = orig
            if orig is not None and sale is not None and orig < sale:
                orig = sale
            return sale, orig
    return None, None


class LinkExtractor:
    """Extracts AliExpress product IDs from text, entities, and short redirect links."""

    def __init__(
        self,
        db: Database,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._db = db
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(DEFAULT_TIMEOUT_SECONDS),
            follow_redirects=False,
            verify=True,
            headers=_DEFAULT_HEADERS,
        )

    async def aclose(self) -> None:
        """Close the HTTP client if this instance created it."""
        if self._owns_client:
            await self._client.aclose()

    def find_candidates(
        self,
        text: str | None,
        entities: list[Any] | None = None,
        allow_bare_id: bool = False,
    ) -> list[str]:
        """Find deduplicated AliExpress URLs (and optionally bare product IDs) in order."""
        candidates: list[str] = []
        seen: set[str] = set()

        def _add(item: str) -> None:
            if item and item not in seen:
                seen.add(item)
                candidates.append(item)

        # 1. Inspect Telegram MessageEntity items (text_link and url).
        if entities:
            for entity in entities:
                ent_type = getattr(entity, "type", None)
                raw_url: str | None = None
                if ent_type == "text_link":
                    raw_url = getattr(entity, "url", None)
                elif ent_type == "url" and text:
                    offset = getattr(entity, "offset", None)
                    length = getattr(entity, "length", None)
                    if isinstance(offset, int) and isinstance(length, int):
                        raw_url = _slice_utf16(text, offset, length)
                if raw_url:
                    normalized = _normalize_url(raw_url)
                    if is_candidate_aliexpress_url(normalized):
                        _add(normalized)

        # 2. Inspect plain text for full and schemeless AliExpress URLs.
        matched_spans: list[tuple[int, int]] = []
        if text:
            for match in _FULL_URL_RE.finditer(text):
                matched_spans.append(match.span())
                normalized = _normalize_url(match.group(0))
                if is_candidate_aliexpress_url(normalized):
                    _add(normalized)

            for match in _SCHEMELESS_AE_URL_RE.finditer(text):
                start, end = match.span()
                if any(s <= start and end <= e for s, e in matched_spans):
                    continue
                matched_spans.append((start, end))
                normalized = _normalize_url(match.group(0))
                if is_candidate_aliexpress_url(normalized):
                    _add(normalized)

            # 3. Optionally extract bare 11-16 digit IDs outside already-matched URLs.
            if allow_bare_id:
                for match in _BARE_ID_RE.finditer(text):
                    start, end = match.span(1)
                    if any(s <= start and end <= e for s, e in matched_spans):
                        continue
                    _add(match.group(1))

        return candidates

    async def resolve_candidate_with_prices(self, candidate: str) -> ResolvedProduct | None:
        """Resolve a candidate into a product ID plus any USD pdp_npi price hints seen in URLs."""
        token = candidate.strip()
        if not token:
            return None

        if re.fullmatch(r"\d{11,16}", token):
            return ResolvedProduct(product_id=token)

        url = _normalize_url(token)
        if not is_allowed_fetch_url(url):
            logger.warning("Blocked non-allowlisted URL during link resolution")
            return None

        sale_hint, orig_hint = extract_pdp_npi_prices(url)

        # Stage 1: Direct URL extraction (zero network calls).
        direct_id = extract_product_id_from_url(url)
        if direct_id:
            return ResolvedProduct(
                product_id=direct_id,
                sale_price_usd=sale_hint,
                original_price_usd=orig_hint,
            )

        # Stage 2: SQLite URL resolution cache.
        try:
            cached = await self._db.get_cached_url(url)
            if cached:
                return ResolvedProduct(
                    product_id=cached,
                    sale_price_usd=sale_hint,
                    original_price_usd=orig_hint,
                )
        except Exception:
            logger.debug("URL cache lookup failed; continuing with live resolution")

        # Stage 3: Multi-hop SSRF-validated HTTP redirect & HTML parsing.
        resolved = await self._resolve_via_http(url, sale_hint=sale_hint, orig_hint=orig_hint)
        if resolved is not None:
            try:
                await self._db.set_cached_url(url, resolved.product_id)
            except Exception:
                logger.debug("Failed to persist URL resolution cache")
        return resolved

    async def resolve_candidate(self, candidate: str) -> str | None:
        """Resolve a single candidate URL or bare ID into a numeric AliExpress product ID."""
        resolved = await self.resolve_candidate_with_prices(candidate)
        return resolved.product_id if resolved is not None else None

    async def _resolve_via_http(
        self,
        start_url: str,
        *,
        sale_hint: float | None = None,
        orig_hint: float | None = None,
    ) -> ResolvedProduct | None:
        """Follow up to MAX_REDIRECT_HOPS allowlisted hops to uncover a product ID & price hints."""
        current_url = start_url
        visited: set[str] = {start_url}

        for _ in range(MAX_REDIRECT_HOPS):
            if not is_allowed_fetch_url(current_url):
                logger.warning("Aborting redirect chain: disallowed host encountered")
                return None

            s_hint, o_hint = extract_pdp_npi_prices(current_url)
            if s_hint is not None and sale_hint is None:
                sale_hint = s_hint
            if o_hint is not None and orig_hint is None:
                orig_hint = o_hint

            pid = extract_product_id_from_url(current_url)
            if pid:
                return ResolvedProduct(
                    product_id=pid,
                    sale_price_usd=sale_hint,
                    original_price_usd=orig_hint,
                )

            try:
                response = await self._client.get(
                    current_url,
                    follow_redirects=False,
                    headers=_DEFAULT_HEADERS,
                )
            except httpx.HTTPError as exc:
                logger.warning("HTTP error resolving AliExpress short link: %s", exc)
                return None

            # Handle 30x redirects hop-by-hop with strict SSRF re-validation.
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    return None
                next_url = _normalize_url(urljoin(current_url, location.strip()))
                if not is_allowed_fetch_url(next_url):
                    logger.warning("Blocked redirect hop to non-allowlisted host")
                    return None
                if any(marker in next_url.lower() for marker in _CHALLENGE_MARKERS):
                    logger.warning("Encountered AliExpress challenge redirect; stopping cleanly")
                    return None
                ns_hint, no_hint = extract_pdp_npi_prices(next_url)
                if ns_hint is not None and sale_hint is None:
                    sale_hint = ns_hint
                if no_hint is not None and orig_hint is None:
                    orig_hint = no_hint
                pid = extract_product_id_from_url(next_url)
                if pid:
                    return ResolvedProduct(
                        product_id=pid,
                        sale_price_usd=sale_hint,
                        original_price_usd=orig_hint,
                    )
                if next_url in visited:
                    return None
                visited.add(next_url)
                current_url = next_url
                continue

            if response.status_code in (403, 429):
                logger.warning(
                    "AliExpress returned HTTP %s during short-link resolution",
                    response.status_code,
                )
                return None

            if response.status_code >= 400:
                return None

            body = response.text
            body_lower = body.lower()
            if any(marker in body_lower for marker in _CHALLENGE_MARKERS):
                logger.warning("Encountered AliExpress challenge page; stopping cleanly")
                return None

            pid, next_html_url = extract_from_html(body, current_url)
            if pid:
                return ResolvedProduct(
                    product_id=pid,
                    sale_price_usd=sale_hint,
                    original_price_usd=orig_hint,
                )
            if next_html_url and is_allowed_fetch_url(next_html_url) and next_html_url not in visited:
                visited.add(next_html_url)
                current_url = next_html_url
                continue
            return None

        final_pid = extract_product_id_from_url(current_url)
        if not final_pid:
            return None
        return ResolvedProduct(
            product_id=final_pid,
            sale_price_usd=sale_hint,
            original_price_usd=orig_hint,
        )

    async def resolve_products(
        self,
        text: str | None,
        entities: list[Any] | None = None,
        allow_bare_id: bool = False,
        max_items: int = 3,
    ) -> list[ResolvedProduct]:
        """Extract and resolve up to *max_items* unique AliExpress products with URL price hints."""
        if max_items <= 0:
            return []

        candidates = self.find_candidates(
            text=text,
            entities=entities,
            allow_bare_id=allow_bare_id,
        )
        if not candidates:
            return []

        resolved: list[ResolvedProduct] = []
        seen_ids: set[str] = set()
        inspect_limit = max(max_items * 3, 10)

        for candidate in candidates[:inspect_limit]:
            item = await self.resolve_candidate_with_prices(candidate)
            if item and item.product_id not in seen_ids:
                seen_ids.add(item.product_id)
                resolved.append(item)
                if len(resolved) >= max_items:
                    break

        return resolved

    async def resolve_product_ids(
        self,
        text: str | None,
        entities: list[Any] | None = None,
        allow_bare_id: bool = False,
        max_items: int = 3,
    ) -> list[str]:
        """Extract and resolve up to *max_items* unique AliExpress product IDs in order."""
        items = await self.resolve_products(
            text=text,
            entities=entities,
            allow_bare_id=allow_bare_id,
            max_items=max_items,
        )
        return [item.product_id for item in items]
