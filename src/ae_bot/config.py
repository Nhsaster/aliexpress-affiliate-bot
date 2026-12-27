from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    telegram_bot_token: SecretStr
    aliexpress_app_key: str
    aliexpress_app_secret: SecretStr
    aliexpress_tracking_id: str = "default"
    aliexpress_api_url: str = "https://api-sg.aliexpress.com/sync"
    aliexpress_min_request_interval: float = 0.35

    default_country: str = "DZ"
    default_currency: str = "USD"
    default_language: Literal["ar", "dz", "fr"] = "ar"
    enable_custom_emojis: bool = True

    enable_web_enrichment: bool = True
    enrichment_timeout_seconds: float = 4.0
    enrichment_cache_ttl_minutes: int = 20
    enrichment_cooldown_minutes: int = 15

    enrichment_api_base_url: str = ""
    enrichment_api_key: SecretStr = SecretStr("")
    enrichment_api_host: str = ""

    rapidapi_key: SecretStr = SecretStr("")
    rapidapi_host: str = "aliexpress-datahub.p.rapidapi.com"
    rapidapi_endpoint: str = "item_detail_2"
    rapidapi_timeout_seconds: float = 8.0

    customs_warning_usd: float = 350.0
    high_shipping_warning_usd: float = 10.0
    max_links_per_message: int = 3
    user_cooldown_seconds: float = 2.0

    admin_user_ids_raw: str = Field(default="", alias="ADMIN_USER_IDS")

    db_path: str = "data/bot.db"
    log_level: str = "INFO"

    direct_url_template: str = "https://www.aliexpress.com/item/{product_id}.html"
    coins_direct_url_template: str = (
        "https://www.aliexpress.com/item/{product_id}.html?sourceType=620&channel=coin"
    )
    coins_hub_url_template: str = (
        "https://m.aliexpress.com/p/coin-index/index.html"
        "?_immersiveMode=true&from=syicon&productIds={product_id}"
    )
    bundle_deals_url_template: str = (
        "https://www.aliexpress.com/ssr/300000512/BundleDeals2"
        "?disableNav=YES&pha_manifest=ssr&_immersiveMode=true&productIds={product_id}"
    )
    super_deals_url_template: str = (
        "https://www.aliexpress.com/item/{product_id}.html?sourceType=562"
    )

    @property
    def admin_user_ids(self) -> set[int]:
        ids: set[int] = set()
        if not self.admin_user_ids_raw:
            return ids
        for token in self.admin_user_ids_raw.replace(";", ",").split(","):
            cleaned = token.strip()
            if not cleaned:
                continue
            try:
                ids.add(int(cleaned))
            except ValueError:
                continue
        return ids


def get_settings() -> Settings:
    return Settings()
