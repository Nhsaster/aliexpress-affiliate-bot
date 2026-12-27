from __future__ import annotations

from pathlib import Path

from ae_bot.aliexpress.models import CouponRecord
from ae_bot.storage.database import Database


async def test_database_creates_parent_dir_and_user_language(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "dir" / "bot.db"
    async with Database(str(db_file)) as db:
        assert db_file.exists()
        assert await db.get_user_language(42) == "ar"
        assert await db.get_user_language(42, default="fr") == "fr"

        await db.set_user_language(42, "dz")
        assert await db.get_user_language(42) == "dz"

        await db.set_user_language(42, "fr")
        assert await db.get_user_language(42) == "fr"


async def test_database_caches_and_ttl_expiry() -> None:
    async with Database(":memory:") as db:
        # URL cache
        await db.set_cached_url("https://a.aliexpress.com/_abc", "100500111", ttl_days=7)
        assert await db.get_cached_url("https://a.aliexpress.com/_abc") == "100500111"

        await db.set_cached_url("https://a.aliexpress.com/_expired", "100500222", ttl_days=-1)
        assert await db.get_cached_url("https://a.aliexpress.com/_expired") is None

        # Product cache
        await db.set_cached_product("100500111:ar", '{"ok": true}', ttl_minutes=15)
        assert await db.get_cached_product("100500111:ar") == '{"ok": true}'

        await db.set_cached_product("100500111:expired", '{"ok": false}', ttl_minutes=-1)
        assert await db.get_cached_product("100500111:expired") is None

        # Enrichment cache
        await db.set_cached_enrichment("100500111", '{"coins_discount_percent": 15}', ttl_minutes=20)
        assert await db.get_cached_enrichment("100500111") == '{"coins_discount_percent": 15}'

        await db.set_cached_enrichment("100500999", '{"stale": true}', ttl_minutes=-1)
        assert await db.get_cached_enrichment("100500999") is None


async def test_database_coupons_settings_and_stats() -> None:
    async with Database(":memory:") as db:
        assert await db.get_active_coupons() == []

        coupons = [
            CouponRecord(code="DZ3", discount_usd=3.0, min_spend_usd=29.0, label="Choice Day"),
            CouponRecord(code="DZ8", discount_usd=8.0, min_spend_usd=69.0, label="Choice Day"),
            CouponRecord(
                code="OFF1",
                discount_usd=1.0,
                min_spend_usd=5.0,
                label="Inactive",
                active=False,
            ),
        ]
        await db.replace_coupons(coupons)
        active = await db.get_active_coupons()
        assert [c.code for c in active] == ["DZ8", "DZ3"]

        # Replace with empty clears all
        await db.replace_coupons([])
        assert await db.get_active_coupons() == []

        # Settings
        assert await db.get_setting("tracking_id") is None
        await db.set_setting("tracking_id", "algeria_promo")
        assert await db.get_setting("tracking_id") == "algeria_promo"
        await db.set_setting("tracking_id", "algeria_v2")
        assert await db.get_setting("tracking_id") == "algeria_v2"

        # Users + logs + stats
        await db.set_user_language(1001, "ar")
        await db.set_user_language(1002, "dz")
        await db.log_request("1005001", "private", "ok")
        await db.log_request("1005001", "group", "ok")
        await db.log_request("1005002", "private", "not_found")

        stats = await db.get_stats()
        assert stats["total_requests"] == 3
        assert stats["requests_24h"] == 3
        assert stats["total_users"] == 2
        assert stats["unique_products"] == 2
        assert stats["active_coupons"] == 0
        assert stats["status_counts"] == {"ok": 2, "not_found": 1}
        assert stats["chat_type_counts"] == {"private": 2, "group": 1}
