from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import Literal

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ae_bot.aliexpress.models import EnrichedProductBundle, ProductDetail
from ae_bot.bot.emojis import (
    ce,
    emoji_id,
    replace_leading_emoji,
    strip_button_leading_emoji,
)
from ae_bot.bot.i18n import ltr, normalize_lang, t, usd

MAX_CAPTION_LENGTH = 1024
MAX_MESSAGE_LENGTH = 4096
_HAS_LETTERS_RE = re.compile(r"[A-Za-z\u0600-\u06FF]")
ButtonStyle = Literal["primary", "success", "danger"]


class _PlainTextExtractor(HTMLParser):
    """Extract visible text after HTML entity parsing (matching Telegram Bot API limits)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []

    def handle_data(self, data: str) -> None:
        self.chunks.append(data)


def telegram_text_length(markup: str) -> int:
    """Return parsed UTF-16 length after HTML parsing (safe upper bound for Telegram limits)."""
    parser = _PlainTextExtractor()
    parser.feed(markup)
    parser.close()
    plain = "".join(parser.chunks)
    return len(plain.encode("utf-16-le")) // 2


def _is_valid_http_url(url: str | None) -> bool:
    if not url:
        return False
    lowered = url.strip().lower()
    return lowered.startswith("http://") or lowered.startswith("https://")


def _truncate_plain(text: str, max_len: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 1:
        return cleaned[:max_len]
    cut = cleaned[: max_len - 1].rstrip()
    # Avoid cutting mid-word when reasonable
    if " " in cut and len(cut) > max_len // 2:
        word_cut = cut.rsplit(" ", 1)[0].rstrip()
        if word_cut:
            cut = word_cut
    return f"{cut}…"


def _format_percent(pct: float) -> str:
    rounded = round(pct, 1)
    if rounded == int(rounded):
        return f"{int(rounded)}%"
    return f"{rounded:.1f}%"


def _store_trust_badge(rate: float, *, use_custom_emoji: bool = True) -> str:
    if rate >= 95.0:
        return ce("store_verified", enabled=use_custom_emoji, plain_fallback="🟢")
    if rate >= 90.0:
        return "🟡"
    return "🔴"


def _resolve_title(bundle: EnrichedProductBundle) -> str:
    if bundle.product.product_title and bundle.product.product_title.strip():
        return bundle.product.product_title.strip()
    if bundle.sku_detail:
        if bundle.sku_detail.title and bundle.sku_detail.title.strip():
            return bundle.sku_detail.title.strip()
        if bundle.sku_detail.en_title and bundle.sku_detail.en_title.strip():
            return bundle.sku_detail.en_title.strip()
    return f"AliExpress #{bundle.product_id}"


def _label_sep(lang: str) -> str:
    return " : " if lang == "fr" else ": "


def _label_value(
    lang: str,
    key: str,
    value: str,
    *,
    emoji_slot: str | None = None,
    use_custom_emoji: bool = True,
) -> str:
    label = t(lang, key)
    if emoji_slot:
        label = replace_leading_emoji(label, emoji_slot, enabled=use_custom_emoji)
    return f"{label}{_label_sep(lang)}{value}"


def _build_price_line(
    product: ProductDetail,
    lang: str = "ar",
    *,
    use_custom_emoji: bool = True,
) -> str | None:
    effective = product.effective_price_usd
    if effective is None or effective <= 0:
        return None
    parts = [
        _label_value(
            lang,
            "base_price_label",
            f"<b>{usd(effective)}</b>",
            emoji_slot="price",
            use_custom_emoji=use_custom_emoji,
        )
    ]
    original = product.original_price_usd
    if original is not None and original > effective:
        parts.append(f"<s>{usd(original)}</s>")
    discount = product.discount_percent
    if discount is not None and discount > 0:
        fire = ce("fire", enabled=use_custom_emoji, plain_fallback="🔥")
        parts.append(f"<b>{ltr(f'-{discount}%')}</b> {fire}")
    return "  ".join(parts)


def _build_welcome_deal_line(
    bundle: EnrichedProductBundle,
    lang: str,
    *,
    use_custom_emoji: bool = True,
) -> str | None:
    welcome = bundle.enrichment.welcome_deal_price_usd
    effective = bundle.product.effective_price_usd
    if (
        welcome is None
        or welcome <= 0
        or effective is None
        or effective <= 0
        or welcome >= effective
        or round(welcome, 2) >= round(effective, 2)
    ):
        return None
    return _label_value(
        lang,
        "welcome_deal_price_label",
        f"<b>{usd(welcome)}</b>",
        emoji_slot="welcome_deal",
        use_custom_emoji=use_custom_emoji,
    )


def _build_super_deals_line(
    bundle: EnrichedProductBundle,
    lang: str,
    *,
    use_custom_emoji: bool = True,
) -> str | None:
    enr = bundle.enrichment
    if enr.super_deals_price_usd is not None and enr.super_deals_price_usd > 0:
        return _label_value(
            lang,
            "super_deals_price_label",
            f"<b>{usd(enr.super_deals_price_usd)}</b>",
            emoji_slot="super_deals",
            use_custom_emoji=use_custom_emoji,
        )
    return None


def _build_coins_line(
    bundle: EnrichedProductBundle,
    lang: str,
    *,
    use_custom_emoji: bool = True,
) -> str | None:
    enr = bundle.enrichment
    price = enr.coins_price_usd
    pct = enr.coins_discount_percent
    has_price = price is not None and price > 0
    has_pct = pct is not None and pct > 0
    if has_price and has_pct:
        assert price is not None and pct is not None
        pct_str = ltr(f"-{_format_percent(pct)}")
        return _label_value(
            lang,
            "coins_price_label",
            f"<b>{usd(price)}</b> ({pct_str})",
            emoji_slot="coins",
            use_custom_emoji=use_custom_emoji,
        )
    if has_price:
        assert price is not None
        return _label_value(
            lang,
            "coins_price_label",
            f"<b>{usd(price)}</b>",
            emoji_slot="coins",
            use_custom_emoji=use_custom_emoji,
        )
    if has_pct:
        assert pct is not None
        pct_str = ltr(f"-{_format_percent(pct)}")
        return _label_value(
            lang,
            "coins_discount_only_label",
            f"<b>{pct_str}</b>",
            emoji_slot="coins",
            use_custom_emoji=use_custom_emoji,
        )

    effective = bundle.product.effective_price_usd
    if effective is not None and effective > 0:
        return _label_value(
            lang,
            "coins_price_label",
            f"<b>{usd(effective)}</b> <i>({t(lang, 'coins_extra_in_app')})</i>",
            emoji_slot="coins",
            use_custom_emoji=use_custom_emoji,
        )
    return None


def _build_bundle_line(
    bundle: EnrichedProductBundle,
    lang: str,
    *,
    use_custom_emoji: bool = True,
) -> str | None:
    enr = bundle.enrichment
    if (
        enr.is_bundle_deal is True
        and enr.bundle_price_usd is not None
        and enr.bundle_price_usd > 0
    ):
        return _label_value(
            lang,
            "bundle_price_label",
            f"<b>{usd(enr.bundle_price_usd)}</b>",
            emoji_slot="bundle",
            use_custom_emoji=use_custom_emoji,
        )
    return None


def _build_shipping_line(
    bundle: EnrichedProductBundle,
    lang: str,
    *,
    use_custom_emoji: bool = True,
) -> str | None:
    dz = bundle.algeria
    is_choice = bundle.enrichment.is_choice is True
    choice_icon = ce("choice", enabled=use_custom_emoji, plain_fallback="✨")

    ship_part: str | None = None
    if dz.is_free_shipping is True:
        free_icon = ce("free_shipping", enabled=use_custom_emoji, plain_fallback="🟢")
        ship_part = f"{free_icon} {t(lang, 'shipping_free_dz')}"
        if is_choice:
            ship_part = f"{ship_part} (Choice {choice_icon})"
    elif dz.shipping_fee_usd is not None and dz.shipping_fee_usd > 0:
        ship_part = t(lang, "shipping_paid_dz", fee=f"<b>{usd(dz.shipping_fee_usd)}</b>")
        if is_choice:
            ship_part = f"{ship_part} (Choice {choice_icon})"
        if dz.is_high_shipping_trap:
            trap_badge = replace_leading_emoji(
                t(lang, "shipping_trap_badge"),
                "warning",
                enabled=use_custom_emoji,
            )
            ship_part = f"{ship_part} {trap_badge}"

    days_part: str | None = None
    if dz.delivery_days_text and dz.delivery_days_text.strip():
        raw_days = dz.delivery_days_text.strip()
        escaped_days = html.escape(raw_days)
        if _HAS_LETTERS_RE.search(raw_days):
            clock_icon = ce("delivery", enabled=use_custom_emoji, plain_fallback="⏱️")
            days_part = f"{clock_icon} {escaped_days}"
        else:
            days_part = replace_leading_emoji(
                t(lang, "delivery_days", days=ltr(escaped_days)),
                "delivery",
                enabled=use_custom_emoji,
            )

    if ship_part and days_part:
        return f"{ship_part} • {days_part}"
    if ship_part:
        return ship_part
    if days_part and is_choice:
        return f"🇩🇿 {days_part} • {choice_icon} Choice"
    if days_part:
        return f"🇩🇿 {days_part}"
    if is_choice:
        return f"{choice_icon} Choice"
    return None


def _build_rating_and_sales_line(
    bundle: EnrichedProductBundle,
    lang: str,
    *,
    use_custom_emoji: bool = True,
) -> str | None:
    parts: list[str] = []

    score: float | None = None
    if (
        bundle.sku_detail is not None
        and bundle.sku_detail.product_score is not None
        and bundle.sku_detail.product_score > 0
    ):
        score = bundle.sku_detail.product_score
    elif (
        bundle.enrichment.product_score is not None
        and bundle.enrichment.product_score > 0
    ):
        score = bundle.enrichment.product_score

    review_count: int | None = None
    if (
        bundle.sku_detail is not None
        and bundle.sku_detail.review_number is not None
        and bundle.sku_detail.review_number > 0
    ):
        review_count = bundle.sku_detail.review_number
    elif (
        bundle.enrichment.review_count is not None
        and bundle.enrichment.review_count > 0
    ):
        review_count = bundle.enrichment.review_count

    if score is not None:
        score_str = ltr(f"{score:.1f}/5")
        star_icon = ce("rating", enabled=use_custom_emoji, plain_fallback="⭐")
        rating_piece = f"{star_icon} <b>{score_str}</b>"
        if review_count is not None:
            rev = ltr(f"{review_count:,}")
            rating_piece = f"{rating_piece} {t(lang, 'reviews_count', count=rev)}"
        parts.append(rating_piece)
    elif bundle.product.evaluate_rate and bundle.product.evaluate_rate.strip():
        rate_clean = html.escape(bundle.product.evaluate_rate.strip())
        parts.append(
            _label_value(
                lang,
                "positive_rate_label",
                f"<b>{ltr(rate_clean)}</b>",
                emoji_slot="rating",
                use_custom_emoji=use_custom_emoji,
            )
        )

    sales: int | None = None
    if (
        bundle.sku_detail is not None
        and bundle.sku_detail.order_number is not None
        and bundle.sku_detail.order_number > 0
    ):
        sales = bundle.sku_detail.order_number
    elif bundle.product.lastest_volume is not None and bundle.product.lastest_volume > 0:
        sales = bundle.product.lastest_volume
    elif (
        bundle.enrichment.sales_count is not None
        and bundle.enrichment.sales_count > 0
    ):
        sales = bundle.enrichment.sales_count

    if sales is not None:
        parts.append(
            _label_value(
                lang,
                "sales_label",
                f"<b>{ltr(f'{sales:,}+')}</b>",
                emoji_slot="sales",
                use_custom_emoji=use_custom_emoji,
            )
        )

    return " • ".join(parts) if parts else None


def _build_store_line(
    bundle: EnrichedProductBundle,
    lang: str,
    max_store_name_len: int = 80,
    *,
    use_custom_emoji: bool = True,
) -> str | None:
    store_name = (
        bundle.product.shop_name
        or (bundle.sku_detail.store_name if bundle.sku_detail else None)
        or bundle.enrichment.store_name
    )
    store_rate = bundle.enrichment.store_positive_rate

    if not store_name and store_rate is None:
        return None

    rate_suffix = ""
    if store_rate is not None:
        badge = _store_trust_badge(store_rate, use_custom_emoji=use_custom_emoji)
        rate_suffix = f"{badge} <b>{ltr(_format_percent(store_rate))}</b>"

    if store_name:
        clean_name = html.escape(_truncate_plain(store_name, max_store_name_len))
        if rate_suffix:
            return _label_value(
                lang,
                "store_label",
                f"{clean_name} ({rate_suffix})",
                emoji_slot="store",
                use_custom_emoji=use_custom_emoji,
            )
        return _label_value(
            lang,
            "store_label",
            clean_name,
            emoji_slot="store",
            use_custom_emoji=use_custom_emoji,
        )

    return _label_value(
        lang,
        "store_label",
        rate_suffix,
        emoji_slot="store",
        use_custom_emoji=use_custom_emoji,
    )


def _build_alert_lines(
    bundle: EnrichedProductBundle,
    lang: str,
    max_keywords: int = 3,
    *,
    use_custom_emoji: bool = True,
) -> list[str]:
    alerts: list[str] = []
    if bundle.algeria.customs_warning:
        alerts.append(
            replace_leading_emoji(
                t(lang, "customs_warning"),
                "warning",
                enabled=use_custom_emoji,
            )
        )
    if bundle.algeria.restricted_keywords_matched:
        trimmed_kw = [
            _truncate_plain(k, 24)
            for k in bundle.algeria.restricted_keywords_matched[:max_keywords]
        ]
        kw_html = html.escape(", ".join(trimmed_kw))
        alerts.append(
            replace_leading_emoji(
                t(lang, "restricted_warning", keywords=kw_html),
                "restricted",
                enabled=use_custom_emoji,
            )
        )
    if not bundle.links.is_monetized:
        alerts.append(t(lang, "non_monetized_notice"))
    return alerts


def _build_similar_block(
    bundle: EnrichedProductBundle,
    lang: str,
    *,
    use_custom_emoji: bool = True,
) -> list[str]:
    if bundle.links.is_monetized or not bundle.similar_products:
        return []
    lines = [
        replace_leading_emoji(
            t(lang, "similar_products_header"),
            "choice",
            enabled=use_custom_emoji,
        )
    ]
    for item in bundle.similar_products[:2]:
        url = item.promotion_link or item.product_detail_url
        if not _is_valid_http_url(url):
            continue
        assert url is not None
        item_title = html.escape(_truncate_plain(item.product_title or item.product_id, 55))
        price_str = f" — {usd(item.effective_price_usd)}" if item.effective_price_usd else ""
        lines.append(f'• <a href="{html.escape(url, quote=True)}">{item_title}</a>{price_str}')
    return lines if len(lines) > 1 else []


def _compose_caption(
    title_plain: str,
    body_lines: list[str],
    *,
    use_custom_emoji: bool = True,
) -> str:
    product_icon = ce("product", enabled=use_custom_emoji, plain_fallback="🛍️")
    title_line = f"{product_icon} <b>{html.escape(title_plain)}</b>"
    if not body_lines:
        return title_line
    return f"{title_line}\n\n" + "\n".join(body_lines)


def format_photo_caption(
    bundle: EnrichedProductBundle,
    lang: str = "ar",
    *,
    use_custom_emoji: bool = True,
) -> str:
    """Format a Telegram photo caption in HTML, strictly <= 1024 characters."""
    locale = normalize_lang(lang)
    raw_title = " ".join(_resolve_title(bundle).split())

    # Priority-ordered body entries:
    # Core lines = essential prices & shipping
    # Optional slots = dropped from lowest priority upward if caption exceeds 1024
    core_lines: list[str] = []
    for maybe_line in (
        _build_price_line(bundle.product, locale, use_custom_emoji=use_custom_emoji),
        _build_welcome_deal_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_super_deals_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_coins_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_bundle_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_shipping_line(bundle, locale, use_custom_emoji=use_custom_emoji),
    ):
        if maybe_line:
            core_lines.append(maybe_line)

    rating_line = _build_rating_and_sales_line(bundle, locale, use_custom_emoji=use_custom_emoji)
    store_line = _build_store_line(bundle, locale, use_custom_emoji=use_custom_emoji)
    alert_lines = _build_alert_lines(bundle, locale, use_custom_emoji=use_custom_emoji)
    similar_lines = _build_similar_block(bundle, locale, use_custom_emoji=use_custom_emoji)

    optional_slots: list[tuple[str, list[str]]] = []
    if rating_line:
        optional_slots.append(("rating", [rating_line]))
    if store_line:
        optional_slots.append(("store", [store_line]))
    if similar_lines:
        optional_slots.append(("similar", similar_lines))

    def render(
        title_text: str,
        active_slots: list[tuple[str, list[str]]],
        alerts: list[str],
    ) -> str:
        lines: list[str] = list(core_lines)
        for name, slot_lines in active_slots:
            if name != "similar":
                lines.extend(slot_lines)
        if alerts:
            if lines:
                lines.append("")
            lines.extend(alerts)
        for name, slot_lines in active_slots:
            if name == "similar":
                if lines:
                    lines.append("")
                lines.extend(slot_lines)
        return _compose_caption(title_text, lines, use_custom_emoji=use_custom_emoji)

    def _fits_caption(candidate: str) -> bool:
        if telegram_text_length(candidate) > MAX_CAPTION_LENGTH:
            return False
        return use_custom_emoji or len(candidate) <= MAX_CAPTION_LENGTH

    def fit_title(
        active_slots: list[tuple[str, list[str]]],
        alerts: list[str],
        min_title: int,
    ) -> str:
        full = render(raw_title, active_slots, alerts)
        if _fits_caption(full):
            return full
        # Binary search largest plain-text title length that fits under MAX_CAPTION_LENGTH
        lo = min_title
        hi = min(len(raw_title), MAX_CAPTION_LENGTH)
        best: str | None = None
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate_title = _truncate_plain(raw_title, mid)
            rendered = render(candidate_title, active_slots, alerts)
            if _fits_caption(rendered):
                best = rendered
                lo = mid + 1
            else:
                hi = mid - 1
        if best is not None:
            return best
        return render(_truncate_plain(raw_title, min_title), active_slots, alerts)

    # Step 1: Try fitting by truncating title first (down to 48 chars minimum)
    active_slots = list(optional_slots)
    active_alerts = list(alert_lines)
    result = fit_title(active_slots, active_alerts, min_title=48)
    if _fits_caption(result):
        return result

    # Step 2: Trim optional secondary lines from lowest priority upward
    drop_order = ["similar", "store", "rating"]
    for slot_to_drop in drop_order:
        next_slots = [s for s in active_slots if s[0] != slot_to_drop]
        if len(next_slots) == len(active_slots):
            continue
        active_slots = next_slots
        result = fit_title(active_slots, active_alerts, min_title=48)
        if _fits_caption(result):
            return result

    # Step 3: Compact alerts if still over limit (e.g. massive keyword strings)
    if active_alerts:
        active_alerts = _build_alert_lines(
            bundle,
            locale,
            max_keywords=1,
            use_custom_emoji=use_custom_emoji,
        )
        result = fit_title(active_slots, active_alerts, min_title=32)
        if _fits_caption(result):
            return result

    # Step 4: Final safety net — progressively shrink title and drop trailing alerts/core lines
    while not _fits_caption(result) and active_alerts:
        active_alerts.pop()
        result = fit_title(active_slots, active_alerts, min_title=24)

    working_core = list(core_lines)
    while not _fits_caption(result) and len(working_core) > 1:
        working_core.pop()
        result = _compose_caption(
            _truncate_plain(raw_title, 24),
            working_core,
            use_custom_emoji=use_custom_emoji,
        )

    if not _fits_caption(result):
        # Guaranteed valid HTML fallback with tiny title
        return _compose_caption(
            _truncate_plain(raw_title, 16),
            [],
            use_custom_emoji=use_custom_emoji,
        )

    return result


def format_copyable_text(
    bundle: EnrichedProductBundle,
    lang: str = "ar",
    *,
    use_custom_emoji: bool = True,
) -> str:
    """Format a copy-ready HTML text block with raw links for channels/WhatsApp/Facebook."""
    locale = normalize_lang(lang)
    title_plain = _truncate_plain(_resolve_title(bundle), 180)
    product_icon = ce("product", enabled=use_custom_emoji, plain_fallback="🛍️")
    lines: list[str] = [
        replace_leading_emoji(
            t(locale, "copyable_header"),
            "copyable_header",
            enabled=use_custom_emoji,
        ),
        "",
        f"{product_icon} <b>{html.escape(title_plain)}</b>",
    ]

    info_lines: list[str] = []
    for maybe_line in (
        _build_price_line(bundle.product, locale, use_custom_emoji=use_custom_emoji),
        _build_welcome_deal_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_super_deals_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_coins_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_bundle_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_shipping_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_rating_and_sales_line(bundle, locale, use_custom_emoji=use_custom_emoji),
        _build_store_line(bundle, locale, use_custom_emoji=use_custom_emoji),
    ):
        if maybe_line:
            info_lines.append(maybe_line)

    if info_lines:
        lines.append("")
        lines.extend(info_lines)

    alerts = _build_alert_lines(bundle, locale, use_custom_emoji=use_custom_emoji)
    if alerts:
        lines.append("")
        lines.extend(alerts)

    link_rows: list[tuple[str, str, str | None]] = [
        ("coins", t(locale, "copyable_coins_direct"), bundle.links.coins_direct),
        ("fire", t(locale, "copyable_coins_hub"), bundle.links.coins_hub),
    ]
    if bundle.enrichment.is_bundle_deal is not False:
        link_rows.append(
            ("bundle", t(locale, "copyable_bundle_deals"), bundle.links.bundle_deals)
        )
    link_rows.extend(
        [
            ("super_deals", t(locale, "copyable_super_deals"), bundle.links.super_deals),
            ("direct_link", t(locale, "copyable_direct"), bundle.links.direct),
        ]
    )

    valid_link_lines: list[str] = []
    for slot, label, url in link_rows:
        if _is_valid_http_url(url):
            assert url is not None
            decorated_label = replace_leading_emoji(label, slot, enabled=use_custom_emoji)
            valid_link_lines.append(f"{decorated_label}\n{html.escape(url.strip())}")

    if valid_link_lines:
        lines.append("")
        lines.extend(valid_link_lines)

    lines.append("")
    lines.append(t(locale, "copyable_footer"))

    text = "\n".join(lines)
    if telegram_text_length(text) > MAX_MESSAGE_LENGTH:
        # Shrink title cleanly to fit Telegram 4096-char limit without breaking HTML
        short_title = _truncate_plain(_resolve_title(bundle), 60)
        lines[2] = f"{product_icon} <b>{html.escape(short_title)}</b>"
        text = "\n".join(lines)
    return text


def _make_inline_button(
    label: str,
    *,
    emoji_slot: str | None = None,
    style: ButtonStyle | None = None,
    url: str | None = None,
    callback_data: str | None = None,
    use_custom_emoji: bool = True,
) -> InlineKeyboardButton:
    icon_id = emoji_id(emoji_slot, enabled=use_custom_emoji) if emoji_slot else None
    text = strip_button_leading_emoji(label) if icon_id else label
    kwargs: dict[str, object] = {"text": text}
    if url is not None:
        kwargs["url"] = url
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if icon_id is not None:
        kwargs["icon_custom_emoji_id"] = icon_id
    if use_custom_emoji and style is not None:
        kwargs["style"] = style
    return InlineKeyboardButton(**kwargs)  # type: ignore[arg-type]


def build_deal_keyboard(
    bundle: EnrichedProductBundle,
    lang: str = "ar",
    *,
    use_custom_emoji: bool = True,
) -> InlineKeyboardMarkup:
    """Build the 4-row inline keyboard for a deal card (with Premium icons & colors)."""
    locale = normalize_lang(lang)
    rows: list[list[InlineKeyboardButton]] = []

    # Row 1: Coins Direct (green) + Coins Hub (hot red)
    row1: list[InlineKeyboardButton] = []
    if _is_valid_http_url(bundle.links.coins_direct):
        row1.append(
            _make_inline_button(
                t(locale, "btn_coins_direct"),
                emoji_slot="coins",
                style="success",
                url=bundle.links.coins_direct.strip(),  # type: ignore[union-attr]
                use_custom_emoji=use_custom_emoji,
            )
        )
    if _is_valid_http_url(bundle.links.coins_hub):
        row1.append(
            _make_inline_button(
                t(locale, "btn_coins_hub"),
                emoji_slot="fire",
                style="danger",
                url=bundle.links.coins_hub.strip(),  # type: ignore[union-attr]
                use_custom_emoji=use_custom_emoji,
            )
        )
    if row1:
        rows.append(row1)

    # Row 2: Bundle Deals (only when URL present AND is_bundle_deal is not False) + SuperDeals
    row2: list[InlineKeyboardButton] = []
    if (
        _is_valid_http_url(bundle.links.bundle_deals)
        and bundle.enrichment.is_bundle_deal is not False
    ):
        btn_key = (
            "btn_bundle_verified"
            if bundle.enrichment.is_bundle_deal is True
            else "btn_bundle_unverified"
        )
        row2.append(
            _make_inline_button(
                t(locale, btn_key),
                emoji_slot="bundle",
                style="primary",
                url=bundle.links.bundle_deals.strip(),  # type: ignore[union-attr]
                use_custom_emoji=use_custom_emoji,
            )
        )
    if _is_valid_http_url(bundle.links.super_deals):
        row2.append(
            _make_inline_button(
                t(locale, "btn_super_deals"),
                emoji_slot="super_deals",
                style="primary",
                url=bundle.links.super_deals.strip(),  # type: ignore[union-attr]
                use_custom_emoji=use_custom_emoji,
            )
        )
    if row2:
        rows.append(row2)

    # Row 3: Direct Link + Copyable Text
    row3: list[InlineKeyboardButton] = []
    if _is_valid_http_url(bundle.links.direct):
        row3.append(
            _make_inline_button(
                t(locale, "btn_direct"),
                emoji_slot="direct_link",
                url=bundle.links.direct.strip(),  # type: ignore[union-attr]
                use_custom_emoji=use_custom_emoji,
            )
        )
    row3.append(
        _make_inline_button(
            t(locale, "btn_copy"),
            emoji_slot="copy",
            callback_data=f"copy:{bundle.product_id}",
            use_custom_emoji=use_custom_emoji,
        )
    )
    rows.append(row3)

    # Row 4: Language Switcher
    rows.append(
        [
            _make_inline_button(
                t(locale, "btn_lang"),
                emoji_slot="lang",
                callback_data=f"langmenu:{bundle.product_id}",
                use_custom_emoji=use_custom_emoji,
            ),
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_language_keyboard(
    product_id: str | None = None,
    lang: str = "ar",
    *,
    use_custom_emoji: bool = True,
) -> InlineKeyboardMarkup:
    """Build inline language picker buttons for ar / dz / fr."""
    locale = normalize_lang(lang)
    suffix = f":{product_id}" if product_id else ""
    buttons = [
        _make_inline_button(
            t(locale, "lang_btn_ar"),
            style="primary" if locale == "ar" else None,
            callback_data=f"setlang:ar{suffix}",
            use_custom_emoji=use_custom_emoji,
        ),
        _make_inline_button(
            t(locale, "lang_btn_dz"),
            style="primary" if locale == "dz" else None,
            callback_data=f"setlang:dz{suffix}",
            use_custom_emoji=use_custom_emoji,
        ),
        _make_inline_button(
            t(locale, "lang_btn_fr"),
            style="primary" if locale == "fr" else None,
            callback_data=f"setlang:fr{suffix}",
            use_custom_emoji=use_custom_emoji,
        ),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


def format_hot_deals(
    products: list[ProductDetail],
    lang: str = "ar",
    keywords: str | None = None,
    *,
    use_custom_emoji: bool = True,
) -> str:
    """Format trending/hot AliExpress products in HTML (USD only)."""
    locale = normalize_lang(lang)
    if not products:
        return t(locale, "no_hot_deals")

    if keywords and keywords.strip():
        raw_header = t(locale, "hot_deals_header_kw", keywords=html.escape(keywords.strip()))
    else:
        raw_header = t(locale, "hot_deals_header")
    header = replace_leading_emoji(raw_header, "hot", enabled=use_custom_emoji)

    lines = [header, ""]
    link_icon = ce("direct_link", enabled=use_custom_emoji, plain_fallback="🔗")
    for idx, product in enumerate(products, start=1):
        title = html.escape(_truncate_plain(product.product_title or product.product_id, 85))
        entry_parts = [f"<b>{idx}.</b> {title}"]

        meta_parts: list[str] = []
        price_line = _build_price_line(product, locale, use_custom_emoji=use_custom_emoji)
        if price_line:
            meta_parts.append(price_line)
        if product.lastest_volume is not None and product.lastest_volume > 0:
            meta_parts.append(
                _label_value(
                    locale,
                    "sales_label",
                    ltr(f"{product.lastest_volume:,}+"),
                    emoji_slot="sales",
                    use_custom_emoji=use_custom_emoji,
                )
            )
        if meta_parts:
            entry_parts.append("   " + " • ".join(meta_parts))

        link = product.promotion_link or product.product_detail_url
        if _is_valid_http_url(link):
            assert link is not None
            entry_parts.append(
                f'   {link_icon} <a href="{html.escape(link.strip(), quote=True)}">'
                f"{t(locale, 'hot_deal_open')}</a>"
            )

        candidate = "\n".join(lines + ["\n".join(entry_parts), ""])
        if len(candidate) > MAX_MESSAGE_LENGTH - 32:
            break
        lines.append("\n".join(entry_parts))
        lines.append("")

    return "\n".join(lines).strip()
