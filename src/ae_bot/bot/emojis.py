from __future__ import annotations

import re
from dataclasses import dataclass

EMOJI_PACK_NAME = "ZEROX_660_by_TgEmodziBot"


@dataclass(frozen=True)
class EmojiSpec:
    """Visually-verified Telegram custom emoji mapping with exact pack alt fallback."""

    custom_id: str
    fallback: str


# Every entry below was fetched via Bot API getStickerSet("ZEROX_660_by_TgEmodziBot")
# and visually verified so both the animated artwork and its Telegram alt fallback match.
CUSTOM_EMOJIS: dict[str, EmojiSpec] = {
    "product": EmojiSpec("6267172559851099903", "📌"),
    "price": EmojiSpec("6267068789146260253", "💰"),
    "welcome_deal": EmojiSpec("6267117038808870117", "🎉"),
    "super_deals": EmojiSpec("6284971355297290197", "⚡️"),
    "coins": EmojiSpec("6266864696595323855", "💎"),
    "fire": EmojiSpec("6285289874366928559", "🔥"),
    "hot": EmojiSpec("6267058648728474885", "🔥"),
    "bundle": EmojiSpec("6269369495752545904", "🎁"),
    "free_shipping": EmojiSpec("6266787022111773140", "✅"),
    "choice": EmojiSpec("6285088169817805553", "✨"),
    "delivery": EmojiSpec("6285240160120477644", "⏰"),
    "rating": EmojiSpec("6267298050205553492", "⭐️"),
    "sales": EmojiSpec("6266973397922616654", "🏆"),
    "store": EmojiSpec("6266995104687330978", "👑"),
    "store_verified": EmojiSpec("6282650728632687319", "✅"),
    "warning": EmojiSpec("6267039884016358504", "⚠️"),
    "restricted": EmojiSpec("6267144651153609853", "🚨"),
    "direct_link": EmojiSpec("6267115986541877538", "⛓"),
    "copy": EmojiSpec("6266794310671275367", "💬"),
    "lang": EmojiSpec("6285048454255220485", "🌐"),
    "searching": EmojiSpec("6267229004311303657", "⌛"),
    "copyable_header": EmojiSpec("6267129592998270736", "📣"),
    "welcome": EmojiSpec("6264777724741556322", "✉️"),
    "admin": EmojiSpec("6267097569722111582", "👑"),
    "top": EmojiSpec("6267192196441577181", "🔝"),
}

_LEADING_EMOJI_TOKEN_RE = re.compile(r"^[^\s<>&\w\u0600-\u06FF]+\s*")
_TRAILING_SPARKLES_RE = re.compile(r"\s*✨\s*$")


def ce(slot: str, *, enabled: bool = True, plain_fallback: str | None = None) -> str:
    """Return a Telegram HTML <tg-emoji> tag when enabled, or a plain emoji fallback."""
    spec = CUSTOM_EMOJIS.get(slot)
    if spec is None:
        return plain_fallback or ""
    if enabled:
        return f'<tg-emoji emoji-id="{spec.custom_id}">{spec.fallback}</tg-emoji>'
    return plain_fallback if plain_fallback is not None else spec.fallback


def emoji_id(slot: str, *, enabled: bool = True) -> str | None:
    """Return the raw custom_emoji_id for InlineKeyboardButton.icon_custom_emoji_id."""
    if not enabled:
        return None
    spec = CUSTOM_EMOJIS.get(slot)
    return spec.custom_id if spec is not None else None


def replace_leading_emoji(text: str, slot: str, *, enabled: bool = True) -> str:
    """Replace the leading standard emoji in a localized label with a custom <tg-emoji> tag."""
    if not enabled or slot not in CUSTOM_EMOJIS:
        return text
    stripped = _LEADING_EMOJI_TOKEN_RE.sub("", text, count=1).lstrip()
    if not stripped:
        return ce(slot, enabled=True)
    return f"{ce(slot, enabled=True)} {stripped}"


def strip_button_leading_emoji(text: str, *, strip_trailing_sparkles: bool = False) -> str:
    """Strip duplicate leading emoji from button labels when icon_custom_emoji_id is set."""
    cleaned = _LEADING_EMOJI_TOKEN_RE.sub("", text, count=1).lstrip()
    if strip_trailing_sparkles:
        cleaned = _TRAILING_SPARKLES_RE.sub("", cleaned).rstrip()
    return cleaned or text


def is_custom_emoji_bad_request(exc: Exception) -> bool:
    """Detect Telegram BadRequest errors caused by custom emoji or button style restrictions."""
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "custom_emoji",
            "custom emoji",
            "icon_custom_emoji",
            "document_invalid",
            "tg-emoji",
            "button_style",
            "premium",
        )
    )
